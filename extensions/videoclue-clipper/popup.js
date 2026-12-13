/* VideoClue Clipper Popup: delegates pairing, fast import & tab capture to Service Worker; preserves manual media choice. */
'use strict';

const $ = (id) => document.getElementById(id);
const Select = window.VideoClueSelect;

const ui = {
  endpoint: 'http://127.0.0.1:8765',
  token: '',
  clientId: '',
  pendingPairing: null,
  connected: false,
  maxUploadMb: 200,
  asrEngine: 'none',
  asrLocality: 'off',
  tab: null,
  pageInfo: null,
  manualSelection: false,
  selectedCandidateKey: '',
  selectedCandidateIdx: 0,
  pairingUiTimer: null,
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

function currentCandidate() {
  const cands = ui.pageInfo?.candidates || [];
  if (ui.manualSelection && ui.selectedCandidateKey) {
    return cands.find((c) => c.key === ui.selectedCandidateKey) || null;
  }
  return cands[ui.selectedCandidateIdx] || cands[0] || null;
}

function updateButtons() {
  const ready = ui.connected && Boolean(ui.token);
  const swPhase = ui.swState?.phase || 'idle';
  const swMode = ui.swState?.mode || '';
  const recActive = swMode === 'tab_capture' && (swPhase === 'recording' || swPhase === 'uploading');
  const fastActive = swMode === 'fast_import' && (swPhase === 'downloading' || swPhase === 'uploading');
  const cand = currentCandidate();
  const hasDirectUrl = cand && /^https?:\/\//i.test(cand.src || '');

  $('fastImportBtn').disabled = !ready || recActive || fastActive || !hasDirectUrl;
  $('fastImportBtn').classList.toggle('hidden', fastActive);
  $('cancelFastBtn').classList.toggle('hidden', !fastActive);

  $('startCaptureBtn').disabled = !ready || recActive || fastActive || !ui.tab;
  $('startCaptureBtn').classList.toggle('hidden', recActive);
  $('captureControls').classList.toggle('hidden', !recActive);
  $('stopCaptureBtn').disabled = swPhase === 'uploading';

  const hasJob = Boolean(ui.activeJobId);
  $('jobActions').classList.toggle('hidden', !hasJob);
  $('cancelJobBtn').disabled = swPhase === 'cancelling';
  $('cancelJobBtn').textContent = swPhase === 'cancelling' ? '取消中…' : '取消本机转写任务';
}

async function loadStorage() {
  const saved = await chrome.storage.local.get(['vcEndpoint', 'vcToken', 'vcClientId', 'vcPendingPairing']);
  const ep = Select.normalizeLoopbackEndpoint(saved.vcEndpoint || 'http://127.0.0.1:8765');
  ui.endpoint = ep || 'http://127.0.0.1:8765';
  ui.token = saved.vcToken || '';
  ui.clientId = saved.vcClientId || '';
  ui.pendingPairing = saved.vcPendingPairing || null;
  $('endpoint').value = ui.endpoint;
}

async function saveEndpointStorage() {
  await chrome.storage.local.set({ vcEndpoint: ui.endpoint });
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

function renderPairingBox() {
  const box = $('pairingBox');
  clearInterval(ui.pairingUiTimer);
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
      const resp = await chrome.runtime.sendMessage({ type: 'CLEAR_PAIRING' });
      applyPairingState(resp?.pairing || { token: '', clientId: '', pending: null });
      setStatus('已清除本地配对凭证，请重新发起配对');
    });
    return;
  }
  if (ui.pendingPairing && Date.now() < Number(ui.pendingPairing.expiresAt || 0)) {
    const p = ui.pendingPairing;
    const renderCountdown = () => {
      const left = Math.max(0, Math.ceil((p.expiresAt - Date.now()) / 1000));
      const el = $('pairCountdown');
      if (el) el.textContent = `可先切换网页批准，关闭弹窗不丢失进度（剩余 ${left}s）…`;
      if (left <= 0) {
        clearInterval(ui.pairingUiTimer);
        syncPairingFromSw();
      }
    };
    box.innerHTML = `
      <div>配对码（请在本机网页顶部点击「批准配对」）：</div>
      <div class="pairing-code">${p.code}</div>
      <div class="row" style="margin:6px 0">
        <button id="openPairWebBtn" class="secondary small">打开本机审批页</button>
        <button id="checkPairNowBtn" class="ghost small">检查批准结果</button>
      </div>
      <div id="pairCountdown" class="hint"></div>
    `;
    renderCountdown();
    ui.pairingUiTimer = setInterval(renderCountdown, 1000);
    $('openPairWebBtn').addEventListener('click', () => {
      if (Select.normalizeLoopbackEndpoint(ui.endpoint)) {
        chrome.tabs.create({ url: ui.endpoint });
      }
    });
    $('checkPairNowBtn').addEventListener('click', syncPairingFromSw);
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

function applyPairingState(pairing) {
  if (!pairing) return;
  ui.token = pairing.token || '';
  ui.clientId = pairing.clientId || '';
  ui.pendingPairing = pairing.pending || null;
  renderPairingBox();
  updateButtons();
  if (pairing.justApproved) {
    setStatus('配对成功！可以开始导入或录制', 'ok');
  } else if (pairing.expired) {
    setStatus('配对码已过期，请重新发起配对', 'err');
  }
}

async function startPairing() {
  const resp = await chrome.runtime.sendMessage({
    type: 'START_PAIRING',
    endpoint: ui.endpoint,
    clientName: 'VideoClue Clipper',
  });
  if (!resp || !resp.ok) {
    setStatus(`发起配对失败：${resp?.error || '未知错误'}`, 'err');
    return;
  }
  applyPairingState(resp.pairing);
  setStatus('已生成 6 位配对码，可点击「打开本机审批页」批准，关闭本弹窗也不影响配对');
}

async function syncPairingFromSw() {
  const resp = await chrome.runtime.sendMessage({ type: 'CHECK_PAIRING' }).catch(() => null);
  if (resp?.ok && resp.pairing) {
    applyPairingState(resp.pairing);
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
  await saveEndpointStorage();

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
  } catch (_) {
    ui.connected = false;
    $('connBadge').className = 'badge bad';
    $('connBadge').textContent = '未连接';
    renderAsrBadge();
    renderPairingBox();
    updateButtons();
    setStatus('未检测到本机 VideoClue 服务，请先运行 videoclue serve', 'err');
  }
}

function collectPageMediaInTab() {
  const metaContent = (sel) => document.querySelector(sel)?.getAttribute('content')?.trim() || '';
  const title =
    metaContent('meta[property="og:title"]') ||
    metaContent('meta[name="title"]') ||
    document.title ||
    '';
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

function renderCandidateMeta() {
  const best = currentCandidate();
  const bestLabel = best
    ? `${best.tag.toUpperCase()} · ${best.playing ? '播放中' : '已暂停'} · ${best.duration ? fmtTime(best.duration) : '未知时长'} · ${/^https?:\/\//i.test(best.src) ? '直链' : (best.src?.startsWith('blob:') ? 'blob 流媒体' : '无直链')}`
    : '未检测到媒体元素（仍可录制标签页音频）';
  $('pageMeta').textContent = `平台：${ui.pageInfo?.platform || 'web'} · ${bestLabel}`;
}

async function probeActiveTab({ preserveSelection = false } = {}) {
  const prevUrl = ui.pageInfo?.canonicalUrl || ui.pageInfo?.url || '';
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  ui.tab = tab || null;
  if (!tab || !tab.id || !/^https?:\/\//i.test(tab.url || '')) {
    ui.pageInfo = null;
    ui.manualSelection = false;
    ui.selectedCandidateKey = '';
    ui.selectedCandidateIdx = 0;
    $('pageTitle').textContent = '当前标签页不是可采集网页';
    $('pageMeta').textContent = '';
    $('feedWarn').classList.add('hidden');
    $('candidateWrap').classList.add('hidden');
    updateButtons();
    return { info: null, selectionMissing: false, pageChanged: false };
  }

  let raw = { url: tab.url, title: tab.title || '', author: '', viewport: { width: 1280, height: 720 }, candidates: [] };
  try {
    const [{ result }] = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: collectPageMediaInTab,
    });
    if (result) raw = result;
  } catch (_) { /* ignore when script injection blocked */ }

  const classified = Select.classifyPageUrl(raw.url || tab.url);
  const ranked = Select.rankCandidates(raw.candidates, raw.viewport);
  const newUrl = classified.canonicalUrl || raw.url || tab.url;
  const pageChanged = Boolean(preserveSelection && prevUrl && newUrl && prevUrl !== newUrl);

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

  let selectionMissing = false;
  if (pageChanged || !preserveSelection) {
    ui.manualSelection = false;
    ui.selectedCandidateIdx = 0;
    ui.selectedCandidateKey = ranked.candidates[0]?.key || '';
  } else {
    const resolved = Select.resolveSelection(ranked.candidates, ui.selectedCandidateKey, ui.manualSelection);
    if (resolved.missing) {
      selectionMissing = true;
      ui.manualSelection = false;
      ui.selectedCandidateIdx = 0;
      ui.selectedCandidateKey = ranked.candidates[0]?.key || '';
    } else {
      ui.selectedCandidateIdx = Math.max(0, resolved.index);
      ui.selectedCandidateKey = resolved.selected?.key || '';
    }
  }

  $('pageTitle').textContent = ui.pageInfo.title || '(无标题)';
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
    sel.value = String(ui.selectedCandidateIdx);
    candWrap.classList.remove('hidden');
  } else {
    candWrap.classList.add('hidden');
  }

  renderCandidateMeta();
  updateButtons();
  return { info: ui.pageInfo, selectionMissing, pageChanged };
}

async function startFastImport() {
  const { info, selectionMissing, pageChanged } = await probeActiveTab({ preserveSelection: true });
  if (pageChanged) {
    setStatus('页面已切换到新视频，请确认媒体选择后再点击导入', 'err');
    return;
  }
  if (selectionMissing) {
    setStatus('之前手动选择的媒体已不在当前页面，请重新选择后再导入', 'err');
    return;
  }
  const cand = currentCandidate();
  if (!info || !cand || !/^https?:\/\//i.test(cand.src || '')) {
    setStatus('当前视频无直接可拉取的 HTTP 媒体地址（如 blob/MSE），请改用「录制当前标签页音频（播完后转写）」', 'err');
    return;
  }
  const resp = await chrome.runtime.sendMessage({
    type: 'START_FAST_IMPORT',
    endpoint: ui.endpoint,
    token: ui.token,
    mediaSrc: cand.src,
    sourceUrl: info.canonicalUrl || '',
    title: info.title || '',
    author: info.author || '',
    platform: info.platform || 'web',
    expectedDuration: cand.duration || 0,
    maxUploadMb: ui.maxUploadMb,
  });
  if (!resp || !resp.ok) {
    setStatus(`启动快速导入失败：${resp?.error || '未知错误'}`, 'err');
    return;
  }
  applySwState(resp.state);
}

async function startTabCapture() {
  const { info, selectionMissing, pageChanged } = await probeActiveTab({ preserveSelection: true });
  if (pageChanged) {
    setStatus('页面已切换到新视频，请确认后再开始录制', 'err');
    return;
  }
  if (selectionMissing) {
    setStatus('之前手动选择的媒体已不在当前页面，请重新选择后再录制', 'err');
    return;
  }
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
          setStatus('转写任务已确认取消，未写入知识库');
        } else {
          setStatus(`转写结束：${job.status} · ${job.error?.message || job.error || job.message || ''}`, 'err');
        }
        ui.activeJobId = '';
        if (ui.swState && ui.swState.jobId === jobId) {
          ui.swState = { ...ui.swState, phase: job.status === 'CANCELLED' ? 'cancelled' : 'done' };
        }
        updateButtons();
      } else {
        const prefix = ui.swState?.phase === 'cancelling' ? '正在取消转写任务，等待本机确认' : '本机转写中';
        setStatus(`${prefix}：${job.stage || job.status}${job.message ? ' · ' + job.message : ''}`);
      }
    } catch (err) {
      clearInterval(ui.jobTimer);
      setStatus(`查询任务状态失败：${err.message}`, 'err');
    }
  }, 1200);
}

function applySwState(state) {
  ui.swState = state;
  if (!state || state.phase === 'idle') {
    updateButtons();
    return;
  }
  if (state.phase === 'downloading' || state.phase === 'recording' || state.phase === 'uploading') {
    setStatus(state.message || '后台处理中…');
  } else if ((state.phase === 'processing' || state.phase === 'cancelling') && state.jobId) {
    setStatus(state.message || '等待本机转写完成…');
    if (ui.activeJobId !== state.jobId) startJobPoll(state.jobId);
  } else if (state.phase === 'error') {
    setStatus(state.error || '导入或录制失败', 'err');
  } else if (state.phase === 'cancelled') {
    setStatus(state.message || '已取消');
  }
  updateButtons();
}

chrome.runtime.onMessage.addListener((msg) => {
  if (!msg) return;
  if (msg.type === 'STATE_UPDATED') applySwState(msg.state);
  if (msg.type === 'PAIRING_UPDATED') applyPairingState(msg.pairing);
});

$('saveEndpoint').addEventListener('click', checkServer);
$('reprobeBtn').addEventListener('click', () => probeActiveTab({ preserveSelection: false }));
$('candidateSelect').addEventListener('change', (e) => {
  const idx = Number(e.target.value) || 0;
  const cand = ui.pageInfo?.candidates?.[idx];
  ui.selectedCandidateIdx = idx;
  ui.selectedCandidateKey = cand?.key || '';
  ui.manualSelection = Boolean(cand);
  renderCandidateMeta();
  updateButtons();
});
$('fastImportBtn').addEventListener('click', startFastImport);
$('cancelFastBtn').addEventListener('click', async () => {
  const resp = await chrome.runtime.sendMessage({ type: 'CANCEL_FAST_IMPORT' });
  if (resp?.state) applySwState(resp.state);
});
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
    applySwState(resp.state);
    if (resp.state?.phase === 'cancelled') {
      clearInterval(ui.jobTimer);
      ui.activeJobId = '';
      updateButtons();
    }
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
  await syncPairingFromSw();
  await probeActiveTab({ preserveSelection: false });
  const resp = await chrome.runtime.sendMessage({ type: 'GET_STATE' }).catch(() => null);
  if (resp?.ok && resp.state) applySwState(resp.state);
})();
