/* Pure helpers for loopback validation, page classification, media candidate scoring, and selection lock.
 * Compatible with both browser global scope and Node.js CommonJS tests. */
(function (root) {
  'use strict';

  const LOOPBACK_RE = /^http:\/\/(127\.0\.0\.1|localhost)(:\d{1,5})?$/i;

  function normalizeLoopbackEndpoint(raw) {
    const cleaned = String(raw || '').trim().replace(/\/+$/, '');
    if (!LOOPBACK_RE.test(cleaned)) return '';
    try {
      const u = new URL(cleaned);
      if (u.protocol !== 'http:') return '';
      if (u.hostname !== '127.0.0.1' && u.hostname !== 'localhost') return '';
      if (u.username || u.password || u.pathname !== '/' || u.search || u.hash) return '';
      const port = u.port ? Number(u.port) : 80;
      if (!Number.isInteger(port) || port < 1 || port > 65535) return '';
      return `${u.protocol}//${u.host}`;
    } catch (_) {
      return '';
    }
  }

  function classifyPageUrl(rawUrl) {
    const fallback = { platform: 'web', canonicalUrl: '', isFeedPage: false };
    if (!rawUrl || !/^https?:\/\//i.test(rawUrl)) return fallback;
    let u;
    try {
      u = new URL(rawUrl);
    } catch (_) {
      return fallback;
    }
    const host = (u.hostname || '').toLowerCase();
    const path = u.pathname || '/';

    if (host.includes('douyin.com')) {
      const m = /^\/(?:share\/)?video\/(\d+)\/?$/.exec(path);
      const modalId = u.searchParams.get('modal_id') || '';
      const vid = m ? m[1] : (/^\d+$/.test(modalId) ? modalId : '');
      if (vid) {
        return { platform: 'douyin', canonicalUrl: `https://www.douyin.com/video/${vid}`, isFeedPage: false };
      }
      return { platform: 'douyin', canonicalUrl: '', isFeedPage: true };
    }

    if (host.includes('xiaohongshu.com')) {
      const m = /^\/(?:explore|discovery\/item|user\/profile\/[^/]+)\/([a-f0-9]+)\/?$/i.exec(path);
      if (m) {
        return {
          platform: 'xiaohongshu',
          canonicalUrl: `https://www.xiaohongshu.com/explore/${m[1].toLowerCase()}`,
          isFeedPage: false,
        };
      }
      return { platform: 'xiaohongshu', canonicalUrl: '', isFeedPage: true };
    }

    if (host.endsWith('bilibili.com')) {
      const m = /(BV[0-9A-Za-z]{10})/i.exec(path);
      if (m) {
        const p = u.searchParams.get('p') || '';
        const suffix = /^\d+$/.test(p) && Number(p) > 1 ? `?p=${p}` : '';
        return {
          platform: 'bilibili',
          canonicalUrl: `https://www.bilibili.com/video/${m[1]}${suffix}`,
          isFeedPage: false,
        };
      }
      return { platform: 'bilibili', canonicalUrl: '', isFeedPage: true };
    }

    if (host === 'www.youtube.com' || host === 'youtube.com' || host === 'm.youtube.com' || host === 'youtu.be') {
      const vid = host === 'youtu.be' ? path.replace(/^\/+/, '').split('/')[0] : (u.searchParams.get('v') || '');
      if (/^[A-Za-z0-9_-]{11}$/.test(vid)) {
        return { platform: 'youtube', canonicalUrl: `https://www.youtube.com/watch?v=${vid}`, isFeedPage: false };
      }
      return { platform: 'youtube', canonicalUrl: '', isFeedPage: true };
    }

    return { platform: 'web', canonicalUrl: rawUrl, isFeedPage: false };
  }

  function candidateKey(cand) {
    const tag = String(cand?.tag || 'video').toLowerCase();
    const src = String(cand?.src || '').trim();
    const dur = Number.isFinite(cand?.duration) && cand.duration > 0 ? Math.round(cand.duration) : 0;
    if (src) return `${tag}|${src}|${dur}`;
    return `${tag}|idx:${cand?.index ?? 0}|${dur}`;
  }

  function scoreCandidate(cand, viewport) {
    const vw = Math.max(1, Number(viewport?.width) || 1280);
    const vh = Math.max(1, Number(viewport?.height) || 720);
    const playing = !cand.paused && !cand.ended && Number(cand.readyState || 0) >= 2;
    const dur = Number.isFinite(cand.duration) && cand.duration > 0 ? cand.duration : 0;

    let score = 0;
    if (playing) score += 1000;
    else if (!cand.ended && Number(cand.currentTime || 0) > 0) score += 120;

    const r = cand.rect || { left: 0, top: 0, width: 0, height: 0 };
    const w = Math.max(0, Number(r.width) || 0);
    const h = Math.max(0, Number(r.height) || 0);
    const area = w * h;
    let visibleRatio = 0;
    if (area > 0 && cand.visible !== false) {
      const ix = Math.max(0, Math.min(r.left + w, vw) - Math.max(r.left, 0));
      const iy = Math.max(0, Math.min(r.top + h, vh) - Math.max(r.top, 0));
      const visArea = ix * iy;
      visibleRatio = visArea / area;
      if (visArea > 0) {
        score += 400 + Math.round(250 * visibleRatio);
        const cx = r.left + w / 2;
        const cy = r.top + h / 2;
        const dist = Math.hypot((cx - vw / 2) / vw, (cy - vh / 2) / vh);
        score += Math.round(150 * Math.max(0, 1 - dist));
      }
    } else if (cand.tag === 'audio') {
      score += playing ? 300 : 50;
    }

    if (!cand.muted && Number(cand.volume ?? 1) > 0) score += 80;
    const src = String(cand.src || '');
    if (/^https?:\/\//i.test(src)) score += 40;
    score += Math.min(30, Math.floor(dur / 30));

    return { ...cand, key: candidateKey(cand), playing, visibleRatio, score };
  }

  function rankCandidates(candidates, viewport) {
    const scored = (candidates || []).map((c, idx) => scoreCandidate({ ...c, index: c.index ?? idx }, viewport));
    scored.sort((a, b) => b.score - a.score);
    const ambiguous = scored.length > 1 && Math.abs(scored[0].score - scored[1].score) < 120;
    return { candidates: scored, best: scored[0] || null, ambiguous };
  }

  function resolveSelection(candidates, selectedKey, manualSelected) {
    const list = candidates || [];
    if (!manualSelected || !selectedKey) {
      return { selected: list[0] || null, index: list.length ? 0 : -1, missing: false };
    }
    const idx = list.findIndex((c) => c.key === selectedKey);
    if (idx >= 0) {
      return { selected: list[idx], index: idx, missing: false };
    }
    return { selected: null, index: -1, missing: true };
  }

  const api = {
    normalizeLoopbackEndpoint,
    classifyPageUrl,
    candidateKey,
    scoreCandidate,
    rankCandidates,
    resolveSelection,
  };
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  } else {
    root.VideoClueSelect = api;
  }
})(typeof globalThis !== 'undefined' ? globalThis : this);
