const DEFAULT_ENDPOINT = "http://127.0.0.1:8765";

const $ = (id) => document.getElementById(id);

let currentTab = null;
let pageMeta = null;
let endpoint = DEFAULT_ENDPOINT;
let token = "";

let mediaRecorder = null;
let recordedChunks = [];
let captureStream = null;
let audioCtx = null;
let timerHandle = null;
let recStart = 0;

function fmtTime(sec) {
  const s = Math.max(0, Math.floor(sec || 0));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
}

function setStatus(msg, showLink = false) {
  $("statusBox").classList.remove("hidden");
  $("statusText").textContent = msg;
  const link = $("openWeb");
  if (showLink) {
    link.href = endpoint;
    link.classList.remove("hidden");
  } else {
    link.classList.add("hidden");
  }
}

async function loadSettings() {
  const stored = await chrome.storage.local.get(["endpoint", "token"]);
  endpoint = (stored.endpoint || DEFAULT_ENDPOINT).replace(/\/+$/, "");
  token = stored.token || "";
  $("endpointInput").value = endpoint;
}

async function pairService() {
  try {
    const resp = await fetch(`${endpoint}/api/pairing`, { method: "GET" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    token = data.token || "";
    await chrome.storage.local.set({ endpoint, token });
    $("conn").textContent = "已连接";
    $("conn").className = "pill ok";
    return true;
  } catch (err) {
    $("conn").textContent = "未连接";
    $("conn").className = "pill off";
    setStatus(`未连接到本机 VideoClue（${endpoint}）。请先运行 python -m vs_core serve。`);
    return false;
  }
}

function inspectPageScript() {
  const url = location.href;
  const host = location.hostname.toLowerCase();
  let platform = "web";
  if (host.includes("douyin.com")) platform = "douyin";
  else if (host.includes("xiaohongshu.com")) platform = "xiaohongshu";
  else if (host.includes("bilibili.com")) platform = "bilibili";
  else if (host.includes("youtube.com")) platform = "youtube";

  const title = (
    document.querySelector('meta[property="og:title"]')?.content ||
    document.title ||
    ""
  ).trim().slice(0, 240);

  const author = (
    document.querySelector('meta[name="author"]')?.content ||
    document.querySelector('meta[property="og:site_name"]')?.content ||
    ""
  ).trim().slice(0, 100);

  const videos = Array.from(document.querySelectorAll("video, audio"));
  let best = null;
  for (const el of videos) {
    const src = el.currentSrc || el.src || "";
    const dur = Number.isFinite(el.duration) ? el.duration : 0;
    if (!best || (src && !best.src) || dur > best.duration) {
      best = { src, duration: dur, tag: el.tagName.toLowerCase() };
    }
  }
  return {
    url,
    platform,
    title,
    author,
    mediaSrc: best ? best.src : "",
    duration: best ? best.duration : 0,
    isBlob: best ? best.src.startsWith("blob:") : false,
  };
}

async function probeActiveTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  currentTab = tab || null;
  if (!tab || !tab.id || !/^https?:\/\//i.test(tab.url || "")) {
    $("platformLabel").textContent = "当前页面不可采集";
    $("videoTitle").textContent = tab?.title || "非网页标签";
    $("btnFast").disabled = true;
    $("btnCapture").disabled = true;
    return;
  }
  try {
    const [{ result }] = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: inspectPageScript,
    });
    pageMeta = result;
  } catch (err) {
    pageMeta = { url: tab.url, platform: "web", title: tab.title || "", author: "", mediaSrc: "", duration: 0, isBlob: false };
  }

  $("platformLabel").textContent = `来源：${pageMeta.platform}`;
  $("videoTitle").textContent = pageMeta.title || pageMeta.url;
  $("videoInfo").textContent = pageMeta.duration ? `检测到时长约 ${fmtTime(pageMeta.duration)}` : "未检测到直链媒体时长";

  const hasDirectHttp = /^https?:\/\//i.test(pageMeta.mediaSrc || "");
  $("btnFast").disabled = !hasDirectHttp;
  if (hasDirectHttp) {
    $("modeHint").textContent = "检测到可直连媒体地址，可尝试「快速导入」；若失败可改用「播放转写」。";
  } else if (pageMeta.isBlob) {
    $("modeHint").textContent = "当前播放器使用流媒体分片（blob:/MSE），无法直接下载单文件，请使用下方「播放转写」。";
  } else {
    $("modeHint").textContent = "未发现直链视频源，可使用下方「播放转写」采集正在播放的标签页音频。";
  }
}

async function uploadBlob(blob, ext, ingestMethod) {
  if (!token) {
    const ok = await pairService();
    if (!ok) return;
  }
  setStatus(`正在上传媒体（${(blob.size / (1024 * 1024)).toFixed(2)} MiB）到本机 VideoClue…`);
  const resp = await fetch(`${endpoint}/api/ingest/upload`, {
    method: "POST",
    headers: {
      "Content-Type": blob.type || "application/octet-stream",
      "X-VideoClue-Token": token,
      "X-Video-Url": encodeURIComponent(pageMeta?.url || currentTab?.url || ""),
      "X-Video-Title": encodeURIComponent(pageMeta?.title || currentTab?.title || ""),
      "X-Video-Author": encodeURIComponent(pageMeta?.author || ""),
      "X-Video-Platform": encodeURIComponent(pageMeta?.platform || "web"),
      "X-Ingest-Method": ingestMethod,
      "X-Media-Ext": ext,
    },
    body: blob,
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    const msg = data?.error?.message || `HTTP ${resp.status}`;
    throw new Error(msg);
  }
  await pollJob(data.job_id);
}

async function pollJob(jobId) {
  setStatus(`已入队（任务 ${jobId}），本机正在转写…`);
  for (let i = 0; i < 600; i++) {
    await new Promise((r) => setTimeout(r, 2000));
    const resp = await fetch(`${endpoint}/api/job?id=${encodeURIComponent(jobId)}`);
    if (!resp.ok) continue;
    const data = await resp.json();
    if (!data.done) continue;
    if (data.status === "READY") {
      const segs = data.result?.segments ?? "?";
      const cached = data.result?.cached ? "（命中缓存）" : "";
      setStatus(`完成！已入库 ${segs} 段带时间戳字幕${cached}。`, true);
    } else {
      const msg = data.error?.message || data.status;
      setStatus(`转写未完成：${msg}`);
    }
    return;
  }
  setStatus("转写耗时较长，请打开 VideoClue 网页端查看任务进度。", true);
}

async function runFastImport() {
  if (!currentTab?.id || !pageMeta?.mediaSrc) return;
  $("btnFast").disabled = true;
  setStatus("正在当前页面上下文拉取媒体流…");
  try {
    const [{ result }] = await chrome.scripting.executeScript({
      target: { tabId: currentTab.id },
      args: [pageMeta.mediaSrc],
      func: async (mediaUrl) => {
        try {
          const r = await fetch(mediaUrl, { credentials: "include" });
          if (!r.ok) return { error: `媒体请求失败 (HTTP ${r.status})` };
          const buf = await r.arrayBuffer();
          const bytes = new Uint8Array(buf);
          let bin = "";
          const chunk = 0x8000;
          for (let i = 0; i < bytes.length; i += chunk) {
            bin += String.fromCharCode(...bytes.subarray(i, i + chunk));
          }
          return { b64: btoa(bin), mime: r.headers.get("content-type") || "video/mp4" };
        } catch (e) {
          return { error: String(e) };
        }
      },
    });
    if (!result || result.error) {
      throw new Error(`${result?.error || "无法拉取媒体"}；请改用「播放转写」模式。`);
    }
    const raw = atob(result.b64);
    const arr = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i++) arr[i] = raw.charCodeAt(i);
    const mime = (result.mime || "video/mp4").split(";")[0].trim();
    const ext = mime.includes("webm") ? ".webm" : mime.includes("audio/mp4") ? ".m4a" : ".mp4";
    await uploadBlob(new Blob([arr], { type: mime }), ext, "browser_fast");
  } catch (err) {
    setStatus(`快速导入失败：${err.message}`);
  } finally {
    $("btnFast").disabled = !/^https?:\/\//i.test(pageMeta?.mediaSrc || "");
  }
}

function cleanupCapture() {
  if (timerHandle) { clearInterval(timerHandle); timerHandle = null; }
  if (captureStream) { captureStream.getTracks().forEach((t) => t.stop()); captureStream = null; }
  if (audioCtx) { audioCtx.close().catch(() => {}); audioCtx = null; }
  mediaRecorder = null;
  $("recRow").classList.add("hidden");
  $("btnCapture").disabled = false;
}

async function startTabAudioCapture() {
  if (!currentTab?.id) return;
  const ok = await pairService();
  if (!ok) return;
  try {
    const streamId = await new Promise((resolve, reject) => {
      chrome.tabCapture.getMediaStreamId({ targetTabId: currentTab.id }, (id) => {
        if (chrome.runtime.lastError || !id) reject(new Error(chrome.runtime.lastError?.message || "无法获取标签页音频权限"));
        else resolve(id);
      });
    });
    captureStream = await navigator.mediaDevices.getUserMedia({
      audio: { mandatory: { chromeMediaSource: "tab", chromeMediaSourceId: streamId } },
      video: false,
    });
    // Keep audio audible to the user while capturing
    audioCtx = new AudioContext();
    const srcNode = audioCtx.createMediaStreamSource(captureStream);
    srcNode.connect(audioCtx.destination);

    recordedChunks = [];
    const mimeType = MediaRecorder.isTypeSupported("audio/webm;codecs=opus") ? "audio/webm;codecs=opus" : "audio/webm";
    mediaRecorder = new MediaRecorder(captureStream, { mimeType });
    mediaRecorder.ondataavailable = (e) => { if (e.data && e.data.size > 0) recordedChunks.push(e.data); };
    mediaRecorder.start(1000);

    recStart = Date.now();
    $("recTimer").textContent = "● 00:00";
    $("recRow").classList.remove("hidden");
    $("btnCapture").disabled = true;
    timerHandle = setInterval(() => {
      $("recTimer").textContent = `● ${fmtTime((Date.now() - recStart) / 1000)}`;
    }, 500);
    setStatus("正在采集当前标签页音频（保持弹窗打开并播放视频，播完点「停止并转写」）。");
  } catch (err) {
    cleanupCapture();
    setStatus(`启动音频采集失败：${err.message}`);
  }
}

async function stopAndUploadCapture() {
  if (!mediaRecorder) return;
  const recorder = mediaRecorder;
  await new Promise((resolve) => {
    recorder.onstop = resolve;
    recorder.stop();
  });
  const blob = new Blob(recordedChunks, { type: "audio/webm" });
  cleanupCapture();
  if (!blob.size) {
    setStatus("未采集到音频数据，请确认视频正在播放且未静音。");
    return;
  }
  try {
    await uploadBlob(blob, ".webm", "browser_audio");
  } catch (err) {
    setStatus(`上传或转写失败：${err.message}`);
  }
}

document.addEventListener("DOMContentLoaded", async () => {
  await loadSettings();
  await Promise.all([pairService(), probeActiveTab()]);

  $("btnFast").addEventListener("click", runFastImport);
  $("btnCapture").addEventListener("click", startTabAudioCapture);
  $("btnStop").addEventListener("click", stopAndUploadCapture);
  $("btnCancelRec").addEventListener("click", () => {
    if (mediaRecorder && mediaRecorder.state !== "inactive") mediaRecorder.stop();
    recordedChunks = [];
    cleanupCapture();
    setStatus("已取消录制。");
  });
  $("btnPair").addEventListener("click", async () => {
    endpoint = ($("endpointInput").value.trim() || DEFAULT_ENDPOINT).replace(/\/+$/, "");
    await chrome.storage.local.set({ endpoint });
    if (await pairService()) setStatus(`已成功配对 ${endpoint}。`);
  });
});
