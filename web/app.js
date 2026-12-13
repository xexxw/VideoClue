/* VideoClue UI - no framework, no build step. */
const $ = (id) => document.getElementById(id);
const state = { key: '', video: null, collectionId: '', videos: [], group: 5, sync: false };

let subtitleRequest;

function startSubtitleRequest() {
  subtitleRequest?.abort();
  subtitleRequest = new AbortController();
  return subtitleRequest.signal;
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
}
function fmt(sec) {
  const n = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(n / 3600), m = Math.floor((n % 3600) / 60), s = n % 60;
  const pad = (x) => String(x).padStart(2, '0');
  return h ? `${pad(h)}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
}
async function api(path, options) {
  const res = await fetch(path, options);
  const data = await res.json().catch(() => ({}));
  if (!res.ok || data.error) throw new Error(data.error?.message || `HTTP ${res.status}`);
  return data;
}
function post(path, body) {
  return api(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
}
let statusTimer;
function setStatus(msg, isError = false) {
  const el = $('status');
  el.textContent = msg;
  el.classList.add('show');
  el.style.background = isError ? '#fff0ef' : '#fff8e6';
  clearTimeout(statusTimer);
  statusTimer = setTimeout(() => el.classList.remove('show'), 6000);
}
function health(text, ok) {
  $('health').textContent = text;
  $('health').className = 'health ' + (ok ? 'ok' : 'bad');
}

function playerUrl(video, t) {
  if (!video) return null;
  if (video.platform === 'bilibili') {
    const m = /BV[0-9A-Za-z]{10}/.exec(video.video_id || video.url || '');
    return m ? `https://player.bilibili.com/player.html?bvid=${m[0]}&t=${Math.floor(t)}&autoplay=0` : null;
  }
  if (video.platform === 'youtube') {
    return `https://www.youtube.com/embed/${encodeURIComponent(video.video_id)}?start=${Math.floor(t)}`;
  }
  return null;
}
function seek(t) {
  if (!state.sync) return;
  const url = playerUrl(state.video, t);
  if (!url) { setStatus('该来源没有可嵌入的播放器（本地文件）'); return; }
  $('player').src = url;
  $('playerWrap').classList.remove('hidden');
}

function renderVideos(videos) {
  state.videos = videos;
  const box = $('videoList');
  if (!videos.length) { box.innerHTML = '<div class="empty">还没有视频，先解析一个链接</div>'; return; }
  box.innerHTML = videos.map((v, i) => `
    <div class="video-item ${v.key === state.key ? 'active' : ''}" data-key="${esc(v.key)}">
      <span class="idx">${i + 1}</span>
      <span class="name">${esc(v.title || v.video_id)}</span>
      <span class="dur">${fmt(v.duration)}</span>
    </div>`).join('');
  box.querySelectorAll('.video-item').forEach((el) => el.addEventListener('click', () => selectVideo(el.dataset.key)));
  $('stats').textContent = `${videos.length} 个视频`;
  $('batch').disabled = !state.collectionId;
  $('doBatch').disabled = !state.collectionId;
}

function renderRows(rows, highlight) {
  const box = $('subList');
  if (!rows.length) { box.innerHTML = '<div class="empty">没有匹配的字幕</div>'; return; }
  box.innerHTML = rows.map((r) => {
    const label = r.label || `${fmt(r.start)} - ${fmt(r.end)}`;
    let text = esc(r.text || '');
    if (highlight) text = text.replace(new RegExp(`(${highlight.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')})`, 'gi'), '<mark>$1</mark>');
    return `<div class="sub-row" data-start="${r.start}"><time>${esc(label)}</time><p>${text}</p></div>`;
  }).join('');
  box.querySelectorAll('.sub-row').forEach((el) => el.addEventListener('click', () => {
    box.querySelectorAll('.sub-row').forEach((x) => x.classList.remove('active'));
    el.classList.add('active');
    seek(Number(el.dataset.start));
  }));
}

async function selectVideo(key) {
  state.key = key;
  $('search').value = '';
  $('search').disabled = true;
  const signal = startSubtitleRequest();
  try {
    const data = await api(`/api/subtitles?key=${encodeURIComponent(key)}&group=${state.group}`, { signal });
    if (signal.aborted) return;
    state.video = data.video;
    renderRows(data.groups);
    $('summaryBox').textContent = data.summary || '尚未生成总结';
    $('doSummary').disabled = false;
    $('export').disabled = false;
    $('search').disabled = false;
    $('ask').disabled = false;
    $('question').disabled = false;
    renderVideos(state.videos);
  } catch (e) { if (!signal.aborted) setStatus(e.message, true); }
}

async function refreshVideos() {
  const q = state.collectionId ? `?collection_id=${encodeURIComponent(state.collectionId)}` : '';
  const data = await api('/api/videos' + q);
  renderVideos(data.videos);
}

function applyProcessResult(result) {
  // A single-video import must clear any previously selected collection,
  // otherwise the list stays filtered by a stale collection id.
  state.collectionId = result.collection_id || '';
  $('collTitle').textContent = result.collection_title || (state.collectionId ? '合集' : '本地 / 单视频');
  $('collSub').textContent = result.total_in_collection
    ? `${result.total_in_collection} 个视频 · 增量同步已开启`
    : '解析链接后显示视频列表';
  return result.processed?.[0] || result.skipped?.[0] || (result.key ? { key: result.key } : null);
}

function reportProcessResult(result) {
  if (result.errors?.length) {
    setStatus(`${result.errors.length} 项失败：${result.errors[0].message}`, true);
  } else {
    const n = result.processed?.length ?? (result.segments ? 1 : 0);
    setStatus(`完成：新增 ${n} 条，跳过 ${result.skipped?.length || 0} 条`);
  }
}

const MEDIA_RE = /\.(aac|aif|aiff|caf|flac|m4a|m4v|mkv|mov|mp3|mp4|ogg|opus|wav|webm|wma|wmv)$/i;

async function pollJob(jobId) {
  const deadline = Date.now() + 30 * 60 * 1000;
  for (;;) {
    const job = await api('/api/job?id=' + encodeURIComponent(jobId));
    if (job.done) return job;
    if (Date.now() > deadline) throw new Error('任务等待超时，请用视频列表或刷新重试');
    await new Promise((r) => setTimeout(r, 700));
  }
}

async function processUrl() {
  const raw = $('url').value.trim();
  if (!raw) return setStatus('请先粘贴链接或本地音视频 / 字幕路径', true);
  $('go').disabled = true;
  try {
    let first = null;
    if (/https?:\/\//i.test(raw)) {
      const submitted = await post('/api/process/async', {
        url: raw, force: $('force').checked, summarize: $('withSummary').checked, level: $('level').value,
      });
      setStatus(`任务 ${submitted.job_id} 已提交，后台处理中…`);
      const job = await pollJob(submitted.job_id);
      const result = job.error ? { errors: [job.error] } : job.result;
      first = applyProcessResult(result);
      reportProcessResult(result);
    } else if (MEDIA_RE.test(raw)) {
      const submitted = await post('/api/transcribe/async', { path: raw, force: $('force').checked });
      setStatus(`转写任务 ${submitted.job_id} 已提交，本地转写中…`);
      const job = await pollJob(submitted.job_id);
      const result = job.error ? { errors: [job.error] } : job.result;
      first = applyProcessResult(result);
      reportProcessResult(result);
    } else {
      const result = await post('/api/import', { path: raw });
      first = applyProcessResult(result);
      reportProcessResult(result);
    }
    await refreshVideos();
    if (first) await selectVideo(first.key);
  } catch (e) { setStatus(e.message, true); }
  finally { $('go').disabled = false; }
}

async function doSearch(q) {
  if (!q.trim()) return state.key ? selectVideo(state.key) : undefined;
  const signal = startSubtitleRequest();
  try {
    const scope = $('searchAll')?.checked ? '' : `&key=${encodeURIComponent(state.key)}`;
    const data = await api(`/api/search?q=${encodeURIComponent(q)}${scope}&limit=60`, { signal });
    if (signal.aborted) return;
    renderRows(data.hits, q);
  } catch (e) { if (!signal.aborted) setStatus(e.message, true); }
}

$('go').addEventListener('click', processUrl);
$('url').addEventListener('keydown', (e) => { if (e.key === 'Enter') processUrl(); });
$('refresh').addEventListener('click', () => refreshVideos().catch((e) => setStatus(e.message, true)));
$('sync').addEventListener('click', processUrl);
$('groupSize').addEventListener('input', (e) => {
  state.group = Number(e.target.value);
  $('groupVal').textContent = state.group + ' 条';
  if (state.key && !$('search').value.trim()) selectVideo(state.key);
});
$('syncToggle').addEventListener('change', (e) => { state.sync = e.target.checked; });
$('closePlayer').addEventListener('click', () => { $('playerWrap').classList.add('hidden'); $('player').src = 'about:blank'; });
$('search').addEventListener('input', (e) => doSearch(e.target.value));
$('searchAll')?.addEventListener('change', () => {
  const q = $('search').value.trim();
  if (q) doSearch(q);
});
$('export').addEventListener('click', () => {
  if (!state.key) return;
  const fmt = $('exportFmt')?.value || 'md';
  window.location.href = `/api/export?key=${encodeURIComponent(state.key)}&fmt=${encodeURIComponent(fmt)}`;
});
$('doSummary').addEventListener('click', async () => {
  if (!state.key) return;
  try {
    setStatus('正在生成总结…');
    const data = await post('/api/summary', { key: state.key, level: $('level').value });
    $('summaryBox').textContent = data.summary;
    setStatus(data.cached ? '使用已缓存的总结' : '总结完成');
    document.querySelector('[data-tab="summary"]').click();
  } catch (e) { setStatus(e.message, true); }
});
async function batch() {
  if (!state.collectionId) return;
  try {
    setStatus('正在汇总合集…');
    const data = await post('/api/batch-summary', { collection_id: state.collectionId, level: $('level').value });
    $('summaryBox').textContent = data.summary;
    setStatus(`合集总结完成（${data.videos} 集）`);
    document.querySelector('[data-tab="summary"]').click();
  } catch (e) { setStatus(e.message, true); }
}
$('batch').addEventListener('click', batch);
$('doBatch').addEventListener('click', batch);
$('ask').addEventListener('click', async () => {
  const q = $('question').value.trim();
  if (!q || !state.key) return;
  try {
    setStatus('正在检索字幕并回答…');
    const data = await post('/api/ask', { question: q, key: state.key });
    const cites = data.citations.map((c) => `[${c.label}]`).join(' ');
    $('qaBox').textContent = `${data.answer}\n\n来源时间戳：${cites}`;
    setStatus('回答完成');
  } catch (e) { setStatus(e.message, true); }
});
$('question').addEventListener('keydown', (e) => { if (e.key === 'Enter') $('ask').click(); });
async function refreshJobs() {
  const box = $('jobList');
  if (!box) return;
  try {
    const data = await api('/api/jobs');
    const jobs = data.jobs || [];
    if (!jobs.length) { box.innerHTML = '<div class="empty">暂无后台任务记录</div>'; return; }
    box.innerHTML = jobs.slice(0, 30).map((j) => {
      const cls = j.status === 'READY' ? 'ok' : (j.status === 'FAILED' || j.status === 'CANCELLED' ? 'bad' : '');
      const cancelBtn = j.status === 'PROCESSING'
        ? `<button class="ghost small cancel-job" data-id="${esc(j.id)}">取消</button>` : '';
      return `<div class="job-row">
        <span class="j-badge ${cls}">${esc(j.status)}</span>
        <div class="j-main"><div>${esc(j.video_key)} · ${esc(j.stage)}</div>
        <div class="j-sub">${esc(j.message || j.updated_at || '')}</div></div>
        ${cancelBtn}
      </div>`;
    }).join('');
    box.querySelectorAll('.cancel-job').forEach((btn) => btn.addEventListener('click', async () => {
      try {
        await post('/api/job/cancel', { job_id: btn.dataset.id });
        setStatus(`已发送取消信号：${btn.dataset.id}`);
        refreshJobs();
      } catch (e) { setStatus(e.message, true); }
    }));
  } catch (e) { setStatus(e.message, true); }
}

$('refreshJobs')?.addEventListener('click', refreshJobs);
$('revokePairsBtn')?.addEventListener('click', async () => {
  try {
    await post('/api/pairing/revoke', { all: true });
    setStatus('已撤销全部浏览器扩展配对');
    pollPairingRequests();
  } catch (e) { setStatus(e.message, true); }
});

document.querySelectorAll('.tab').forEach((tab) => tab.addEventListener('click', () => {
  document.querySelectorAll('.tab').forEach((t) => t.classList.remove('active'));
  tab.classList.add('active');
  ['subs', 'summary', 'qa', 'jobs'].forEach((name) => $('tab-' + name)?.classList.toggle('hidden', name !== tab.dataset.tab));
  $('toolbar').classList.toggle('hidden', tab.dataset.tab !== 'subs');
  if (tab.dataset.tab === 'jobs') refreshJobs();
}));

(async function init() {
  try {
    const caps = await api('/api/capabilities');
    health(`本地服务 · ${caps.llm_summary ? 'LLM 可用' : 'LLM 未配置'} · ${caps.bilibili_subtitle_auth ? 'B站登录态' : 'B站未登录'}`, true);
  } catch (e) { health('服务未连接', false); }
  try {
    const collections = await api('/api/collections');
    if (collections.collections.length) {
      state.collectionId = collections.collections[0].id;
      $('collTitle').textContent = collections.collections[0].title || '合集';
    }
    await refreshVideos();
    if (state.videos.length) await selectVideo(state.videos[0].key);
  } catch (e) { /* first run: no data yet */ }
  const es = new EventSource('/api/events');
  es.onmessage = (event) => {
    try {
      const ev = JSON.parse(event.data);
      setStatus(`${ev.stage} · ${ev.status}${ev.message ? ' · ' + ev.message : ''}`);
      if (ev.stage === 'DONE' && ev.status === 'READY') refreshVideos().catch(() => {});
    } catch (_) { /* ignore malformed event */ }
  };
  let sseWarned = false;
  es.onerror = () => {
    if (!sseWarned) { sseWarned = true; setStatus('实时进度通道断开，功能仍可正常使用'); }
  };
  pollPairingRequests();
  setInterval(pollPairingRequests, 4000);
})();

let lastPairingRenderKey = '';

async function pollPairingRequests() {
  const bar = $('pairingBar');
  if (!bar) return;
  try {
    const info = await api('/api/pairing/status?brief=1');
    const pairedCount = Number(info.paired_clients || 0);
    const pairedLabel = $('pairedClientsLabel');
    const revokeBtn = $('revokePairsBtn');
    if (pairedLabel) pairedLabel.textContent = `已配对扩展：${pairedCount}`;
    if (revokeBtn) revokeBtn.classList.toggle('hidden', pairedCount <= 0);
    const pending = info.pending || [];
    if (!pending.length) {
      if (lastPairingRenderKey !== '') {
        lastPairingRenderKey = '';
        bar.classList.add('hidden');
        bar.innerHTML = '';
      }
      return;
    }
    const req = pending[0];
    const renderKey = `${req.code}|${req.client_name}|${pairedCount}`;
    if (renderKey === lastPairingRenderKey) return;
    lastPairingRenderKey = renderKey;
    bar.classList.remove('hidden');
    bar.innerHTML = `
      <span>浏览器扩展「${esc(req.client_name)}」请求配对，核对配对码：</span>
      <code>${esc(req.code)}</code>
      <button class="primary small" id="approvePairBtn">批准配对</button>
      ${pairedCount ? `<button class="ghost small" id="revokeAllPairsBtn">撤销全部已配对 (${pairedCount})</button>` : ''}
    `;
    $('approvePairBtn')?.addEventListener('click', async () => {
      try {
        await post('/api/pairing/approve', { code: req.code });
        setStatus(`已批准扩展「${req.client_name}」配对`);
        pollPairingRequests();
      } catch (e) { setStatus(e.message, true); }
    });
    $('revokeAllPairsBtn')?.addEventListener('click', async () => {
      try {
        await post('/api/pairing/revoke', { all: true });
        setStatus('已撤销全部浏览器扩展配对');
        pollPairingRequests();
      } catch (e) { setStatus(e.message, true); }
    });
  } catch (_) { /* ignore when server offline */ }
}
