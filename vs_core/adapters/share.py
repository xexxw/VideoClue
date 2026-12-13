"""Extract a single shared video, normalize mobile links, and redact sensitive error details."""
from __future__ import annotations

import re
from urllib.error import HTTPError
from urllib.parse import parse_qs, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from ..errors import SourceError, ValidationError

_LINK_RE = re.compile(r'https?://[^\s<>"\'`，。！？、；：《》【】（）「」“”‘’]+', re.I)
_SHORT_HOSTS = {"v.douyin.com": "douyin", "xhslink.com": "xhs", "www.xhslink.com": "xhs"}
_DOUYIN_HOSTS = frozenset({"www.douyin.com", "www.iesdouyin.com", "m.douyin.com", "douyin.com"})
_XHS_HOSTS = frozenset({"www.xiaohongshu.com", "xiaohongshu.com"})
_REDACT_PATTERNS = (
    (re.compile(r"((?:[?&]|\b)(?:xsec_token|auth_key|token|sig|signature|SESSDATA|bili_jct)=)[^&\s\"']+", re.I), r"\1***"),
    (re.compile(r"((?:Cookie|Authorization)\s*:\s*)[^\r\n]+", re.I), r"\1***"),
    (re.compile(r"(/Users/|/home/|C:\\\\Users\\\\)[^/\s\\\\\"']+", re.I), r"\1***"),
)


def extract_link(text: str) -> str:
    text = (text or "").strip()
    links = _LINK_RE.findall(text)
    if len(links) > 1:
        raise ValidationError("一次请粘贴一条视频链接，多个视频请用批量导入")
    if not links:
        return text
    link = links[0]
    return link.rstrip(".,);:!'`]") if link != text else link


def redact_error_detail(text: str) -> str:
    """Strip auth tokens, cookies, and local user paths before surfacing error detail."""
    cleaned = str(text or "")
    for pattern, repl in _REDACT_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned[:400]


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _location(url: str, timeout: int) -> str:
    try:
        with build_opener(_NoRedirect).open(Request(url, headers={"User-Agent": "Mozilla/5.0"}),
                                             timeout=timeout):
            return ""
    except HTTPError as exc:
        with exc:
            return exc.headers.get("Location", "") if 300 <= exc.code < 400 else ""
    except OSError:
        return ""


def mobile_link(url: str, timeout: int) -> str:
    parsed = urlsplit(url)
    initial_host = (parsed.hostname or "").lower()
    host = initial_host
    if host in _SHORT_HOSTS:
        family = _SHORT_HOSTS[host]
        allowed_targets = _DOUYIN_HOSTS if family == "douyin" else _XHS_HOSTS
        allowed_short = {h for h, fam in _SHORT_HOSTS.items() if fam == family}
        cur = url
        for _ in range(3):
            loc = _location(cur, timeout)
            if not loc:
                raise SourceError("短链接未解析，请在浏览器打开后复制完整视频地址", stage="resolve", retryable=False)
            resolved = urljoin(cur, loc)
            target = urlsplit(resolved)
            thost = (target.hostname or "").lower()
            if target.scheme not in ("http", "https") or target.username is not None:
                raise SourceError("短链接未解析，请在浏览器打开后复制完整视频地址", stage="resolve", retryable=False)
            if thost in allowed_targets:
                parsed, host = target, thost
                break
            if thost in allowed_short and resolved != cur:
                cur = resolved
                continue
            raise SourceError("短链接未解析，请在浏览器打开后复制完整视频地址", stage="resolve", retryable=False)
        else:
            raise SourceError("短链接未解析，请在浏览器打开后复制完整视频地址", stage="resolve", retryable=False)

    if host in _DOUYIN_HOSTS:
        match = re.fullmatch(r"/(?:share/)?video/([0-9]+)/?", parsed.path)
        vid = parse_qs(parsed.query).get("modal_id", [""])[0]
        if match or re.fullmatch("[0-9]+", vid):
            return "https://www.douyin.com/video/" + (match[1] if match else vid)
    if host in _XHS_HOSTS:
        match = re.fullmatch(r"/(?:explore|discovery/item|user/profile/[^/]+)/([a-f0-9]+)/?", parsed.path, re.I)
        if match:
            return parsed._replace(scheme="https", netloc="www.xiaohongshu.com",
                                   path="/explore/" + match[1].lower(), fragment="").geturl()
    if initial_host in _SHORT_HOSTS:
        raise SourceError("分享地址未指向单条视频，请复制完整视频地址", stage="resolve", retryable=False)
    return url


def canonical_identity(url: str) -> tuple[str, str, str] | None:
    """Return stable (platform, video_id, clean_url) for known canonical single-video URLs."""
    raw = (url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return None
    parsed = urlsplit(raw)
    host = (parsed.hostname or "").lower()
    if host in _DOUYIN_HOSTS:
        match = re.fullmatch(r"/(?:share/)?video/([0-9]+)/?", parsed.path)
        vid = parse_qs(parsed.query).get("modal_id", [""])[0]
        if match or re.fullmatch("[0-9]+", vid):
            real_id = match[1] if match else vid
            return ("douyin", real_id, f"https://www.douyin.com/video/{real_id}")
    if host in _XHS_HOSTS:
        match = re.fullmatch(r"/(?:explore|discovery/item|user/profile/[^/]+)/([a-f0-9]+)/?", parsed.path, re.I)
        if match:
            real_id = match[1].lower()
            return ("xiaohongshu", real_id, f"https://www.xiaohongshu.com/explore/{real_id}")
    if host.endswith("bilibili.com"):
        m_bv = re.search(r"(BV[0-9A-Za-z]{10})", parsed.path, re.I)
        if m_bv:
            part = parse_qs(parsed.query).get("p", [""])[0]
            vid = f"{m_bv.group(1)}_p{part}" if part.isdigit() and int(part) > 1 else m_bv.group(1)
            suffix = f"?p={part}" if part.isdigit() and int(part) > 1 else ""
            return ("bilibili", vid, f"https://www.bilibili.com/video/{m_bv.group(1)}{suffix}")
    if host in ("www.youtube.com", "youtube.com", "m.youtube.com", "youtu.be"):
        vid = parsed.path.strip("/").split("/")[0] if host == "youtu.be" else parse_qs(parsed.query).get("v", [""])[0]
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
            return ("youtube", vid, f"https://www.youtube.com/watch?v={vid}")
    return None
