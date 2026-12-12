"""Bilibili adapter: WBI signing, view/player APIs, subtitles, collections, multi-part."""
from __future__ import annotations

import hashlib
import re
import shutil
import tempfile
import time
import urllib.parse
import urllib.request
import wave
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from ..config import Settings
from ..errors import AuthRequired, SourceError, SubtitleNotFound, UnsupportedURL, ValidationError
from ..http import HttpClient
from ..models import Segment, VideoRef
from ..subtitles import parse_auto, parse_bili_json
from .base import ParsedSource, SourceAdapter
from .media import download_audio, fetch_subtitle_files

BASE = "https://api.bilibili.com"
# Community-documented WBI permutation table (bilibili-API-collect).
MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61,
    26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36,
    20, 34, 44, 52,
]
_BVID = re.compile(r"(BV[0-9A-Za-z]{10})", re.I)
_AVID = re.compile(r"/av(\d+)", re.I)
_PART = re.compile(r"[?&]p=(\d+)")
_SEASON = re.compile(r"[?&]season_id=(\d+)")
_SPACE = re.compile(r"(?:space\.bilibili\.com/|bili:uid:)(\d+)", re.I)


def _fmt_epoch(ts: object) -> str:
    try:
        value = int(ts or 0)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m-%d")


def _parse_length(raw: object) -> float:
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw or "").strip()
    if not text:
        return 0.0
    parts = text.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0.0
    if len(nums) == 2:
        return float(nums[0] * 60 + nums[1])
    if len(nums) == 3:
        return float(nums[0] * 3600 + nums[1] * 60 + nums[2])
    return 0.0


class BilibiliAdapter(SourceAdapter):
    name = "bilibili"

    def __init__(self, settings: Settings, client: HttpClient) -> None:
        super().__init__(settings, client)
        self._wbi_cache: tuple[str, str, float] | None = None

    def _headers(self) -> dict:
        headers = {"Referer": "https://www.bilibili.com/", "Origin": "https://www.bilibili.com"}
        cookie = self.settings.bili_cookie_header()
        if cookie:
            headers["Cookie"] = cookie
        return headers

    # ---- WBI ----------------------------------------------------------------
    def _wbi_keys(self) -> tuple[str, str]:
        if self._wbi_cache and time.time() - self._wbi_cache[2] < 1800:
            return self._wbi_cache[0], self._wbi_cache[1]
        payload = self.client.get_json(f"{BASE}/x/web-interface/nav", headers=self._headers())
        wbi = (payload.get("data") or {}).get("wbi_img") or {}
        img = Path(urllib.parse.urlparse(wbi.get("img_url", "")).path).stem
        sub = Path(urllib.parse.urlparse(wbi.get("sub_url", "")).path).stem
        if not img or not sub:
            raise SourceError("cannot obtain WBI keys from nav")
        self._wbi_cache = (img, sub, time.time())
        return img, sub

    def _signed(self, params: dict) -> dict:
        img, sub = self._wbi_keys()
        raw = img + sub
        mixin = "".join(raw[i] for i in MIXIN_KEY_ENC_TAB if i < len(raw))[:32]
        clean = {k: re.sub(r"[!'()*]", "", str(v)) for k, v in params.items()}
        clean["wts"] = int(time.time())
        query = "&".join(
            f"{urllib.parse.quote(k, safe='')}={urllib.parse.quote(str(v), safe='-._~')}"
            for k, v in sorted(clean.items())
        )
        signed = dict(clean)
        signed["w_rid"] = hashlib.md5((query + mixin).encode()).hexdigest()
        return signed

    # ---- link parsing -------------------------------------------------------
    @staticmethod
    def _follow_short(url: str, timeout: int) -> str:
        if "b23.tv" not in url.lower():
            return url
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.geturl()
        except OSError:
            return url

    def _view(self, params: dict) -> dict:
        payload = self.client.get_json(f"{BASE}/x/web-interface/view", params=params, headers=self._headers())
        if payload.get("code") != 0 or not payload.get("data"):
            raise SourceError(
                "bilibili view API error",
                upstream_code=payload.get("code"),
                upstream_message=payload.get("message"),
            )
        return payload["data"]

    def parse(self, url: str) -> ParsedSource:
        url = self._follow_short(url, self.settings.http_timeout)
        bvid_match = _BVID.search(url)
        avid_match = _AVID.search(url)
        if not bvid_match and not avid_match:
            raise UnsupportedURL("not a bilibili video link", url=url)
        params = {"bvid": bvid_match.group(1)} if bvid_match else {"aid": avid_match.group(1)}
        data = self._view(params)
        title = data.get("title", "")
        pages = data.get("pages") or []
        season = data.get("ugc_season") or {}
        part_match = _PART.search(url)
        part = max(1, int(part_match.group(1))) if part_match else 1
        resolved_bvid = str(data.get("bvid") or (bvid_match.group(1) if bvid_match else f"av{avid_match.group(1)}"))
        if part_match and part > max(1, len(pages)):
            raise ValidationError(
                f"requested part p={part} not found (video has {max(1, len(pages))} part(s))",
                part=part, pages=max(1, len(pages)), bvid=resolved_bvid,
            )

        # Collection link (?season_id=) or a video that belongs to a UGC season.
        season_match = _SEASON.search(url)
        if season_match and not season.get("sections"):
            return self._collection_from_api(season_match.group(1), data.get("owner", {}).get("mid", 0), title)
        if season.get("sections"):
            return self._collection_from_season(
                season,
                current_bvid="" if season_match else resolved_bvid,
                current_data=data,
                part=part if not season_match else 1,
                explicit_part=bool(part_match) and not season_match,
            )

        author = str((data.get("owner") or {}).get("name") or "")
        published_at = _fmt_epoch(data.get("pubdate"))
        description = str(data.get("desc") or "")[:500]
        is_charging = bool(data.get("is_upower_exclusive") or data.get("is_upower_preview")
                           or (data.get("rights") or {}).get("arc_pay"))

        def ref(cid, page: int, page_title: str = "", duration: float = 0) -> VideoRef:
            vid = bvid_match.group(1) if bvid_match else f"av{avid_match.group(1)}"
            key = f"{vid}_p{page}" if len(pages) > 1 else vid
            return VideoRef(
                platform="bilibili", video_id=key, url=f"https://www.bilibili.com/video/{vid}?p={page}",
                title=page_title or title, duration=float(duration or 0),
                cid=str(cid), page=page, author=author, published_at=published_at,
                description=description, extra={"bvid": resolved_bvid, "is_charging": is_charging},
            )

        if len(pages) > 1:
            selected = pages[part - 1]
            item = ref(selected.get("cid"), part, selected.get("part", ""), duration=selected.get("duration", 0))
            return ParsedSource([item], selected=item)
        item = ref(data.get("cid"), 1, duration=data.get("duration", 0))
        return ParsedSource([item], selected=item)

    def discover(self, url: str, limit: int = 30) -> ParsedSource:
        url = self._follow_short(url, self.settings.http_timeout)
        cap = max(1, min(int(limit), 100))
        space_match = _SPACE.search(url)
        if space_match:
            return self._space_videos(space_match.group(1), cap)
        return super().discover(url, cap)

    def _space_videos(self, mid: str, limit: int) -> ParsedSource:
        videos: list[VideoRef] = []
        author_name = ""
        total = 0
        page_size = min(30, limit)
        max_pages = (limit + page_size - 1) // page_size
        for pn in range(1, max_pages + 1):
            params = {"mid": mid, "ps": page_size, "pn": pn, "order": "pubdate"}
            signed = self._signed(params)
            payload = self.client.get_json(
                f"{BASE}/x/space/wbi/arc/search",
                params=signed, headers=self._headers(),
            )
            code = payload.get("code")
            if code != 0:
                hint = (
                    " (run `bili-login` / MCP `start_bili_login` or set VS_BILI_SESSDATA)"
                    if code in (-352, -403, -799) else ""
                )
                raise SourceError(
                    f"bilibili space search failed{hint}",
                    upstream_code=code, upstream_message=payload.get("message"), mid=mid,
                )
            data = payload.get("data") or {}
            vlist = ((data.get("list") or {}).get("vlist")) or []
            total = int((data.get("page") or {}).get("count") or total or len(vlist))
            if not vlist:
                break
            for item in vlist:
                bvid = item.get("bvid") or ""
                if not bvid:
                    continue
                author = str(item.get("author") or author_name)
                if author and not author_name:
                    author_name = author
                is_charging = bool(
                    item.get("is_charging_arc")
                    or (item.get("elec_arc_type") or 0) > 0
                    or item.get("is_upower_exclusive")
                )
                videos.append(VideoRef(
                    platform="bilibili", video_id=bvid,
                    url=f"https://www.bilibili.com/video/{bvid}",
                    title=str(item.get("title") or ""),
                    duration=_parse_length(item.get("length")),
                    page=len(videos) + 1,
                    collection_id=f"bili-space-{mid}",
                    collection_title=author_name or f"UP {mid}",
                    author=author,
                    published_at=_fmt_epoch(item.get("created")),
                    description=str(item.get("description") or "")[:500],
                    extra={"bvid": bvid, "mid": mid, "play": item.get("play", 0), "is_charging": is_charging},
                ))
                if len(videos) >= limit:
                    break
            if len(videos) >= limit or len(videos) >= total:
                break
            time.sleep(0.3)
        return ParsedSource(
            videos=videos,
            collection_id=f"bili-space-{mid}",
            collection_title=author_name or f"UP {mid}",
            total=total or len(videos),
        )

    def _collection_from_season(
        self, season: dict, current_bvid: str = "", current_data: dict | None = None,
        part: int = 1, explicit_part: bool = False,
    ) -> ParsedSource:
        videos: list[VideoRef] = []
        page = 0
        target = current_bvid.lower()
        selected: VideoRef | None = None
        cur_author = str(((current_data or {}).get("owner") or {}).get("name") or "")
        cur_pub = _fmt_epoch((current_data or {}).get("pubdate"))
        cur_desc = str((current_data or {}).get("desc") or "")[:500]
        cur_cid = str((current_data or {}).get("cid") or "")
        cur_dur = float((current_data or {}).get("duration") or 0)
        cur_pages = (current_data or {}).get("pages") or []
        cur_charging = bool(
            (current_data or {}).get("is_upower_exclusive")
            or (current_data or {}).get("is_upower_preview")
            or ((current_data or {}).get("rights") or {}).get("arc_pay")
        )
        for section in season.get("sections") or []:
            for ep in section.get("episodes") or []:
                bvid = ep.get("bvid") or ""
                if not bvid:
                    continue
                page += 1
                arc = ep.get("arc") or {}
                ep_dur = float(ep.get("duration") or arc.get("duration") or 0)
                ep_cid = str(ep.get("cid") or arc.get("cid") or "")
                ep_charging = bool(ep.get("is_upower_exclusive") or arc.get("is_upower_exclusive"))
                author = cur_author
                published_at = _fmt_epoch(arc.get("pubdate"))
                description = str(arc.get("desc") or "")[:500]
                is_target = bool(target and bvid.lower() == target)
                if is_target:
                    ep_dur = ep_dur or cur_dur
                    ep_cid = ep_cid or cur_cid
                    ep_charging = ep_charging or cur_charging
                    published_at = published_at or cur_pub
                    description = description or cur_desc
                extra: dict = {"bvid": bvid}
                if ep_charging:
                    extra["is_charging"] = True
                ref = VideoRef(
                    platform="bilibili", video_id=bvid,
                    url=f"https://www.bilibili.com/video/{bvid}",
                    title=ep.get("title", ""), duration=ep_dur,
                    cid=ep_cid, page=page,
                    collection_id=f"bili-season-{season.get('id')}",
                    collection_title=season.get("title", ""),
                    author=author, published_at=published_at, description=description,
                    extra=extra,
                )
                videos.append(ref)
                if is_target:
                    selected = ref
        if target and current_data:
            if len(cur_pages) > 1 and (explicit_part or part > 1):
                chosen = cur_pages[part - 1]
                selected = VideoRef(
                    platform="bilibili", video_id=f"{current_bvid}_p{part}",
                    url=f"https://www.bilibili.com/video/{current_bvid}?p={part}",
                    title=str(chosen.get("part") or current_data.get("title") or ""),
                    duration=float(chosen.get("duration") or 0),
                    cid=str(chosen.get("cid") or ""), page=part,
                    collection_id=f"bili-season-{season.get('id')}",
                    collection_title=season.get("title", ""),
                    author=cur_author, published_at=cur_pub, description=cur_desc,
                    extra={"bvid": current_bvid, **({"is_charging": True} if cur_charging else {})},
                )
            elif selected is None:
                page += 1
                selected = VideoRef(
                    platform="bilibili", video_id=current_bvid,
                    url=f"https://www.bilibili.com/video/{current_bvid}",
                    title=str(current_data.get("title") or ""), duration=cur_dur,
                    cid=cur_cid, page=page,
                    collection_id=f"bili-season-{season.get('id')}",
                    collection_title=season.get("title", ""),
                    author=cur_author, published_at=cur_pub, description=cur_desc,
                    extra={"bvid": current_bvid, **({"is_charging": True} if cur_charging else {})},
                )
                videos.append(selected)
        return ParsedSource(
            videos, collection_id=f"bili-season-{season.get('id')}",
            collection_title=season.get("title", ""), total=len(videos),
            selected=selected,
        )

    def _collection_from_api(self, season_id: str, mid: int, fallback_title: str) -> ParsedSource:
        videos: list[VideoRef] = []
        page = 0
        for page_num in range(1, 20):
            params: dict = {"mid": mid or 0, "season_id": season_id, "page_num": page_num, "page_size": 30}
            try:
                signed = self._signed(params)
                payload = self.client.get_json(
                    f"{BASE}/x/polymer/web-space/seasons_archives_list",
                    params=signed, headers=self._headers(),
                )
            except SourceError:
                break
            if payload.get("code") != 0:
                break
            block = payload.get("data") or {}
            archives = block.get("archives") or []
            for item in archives:
                bvid = item.get("bvid") or ""
                if not bvid:
                    continue
                page += 1
                videos.append(VideoRef(
                    platform="bilibili", video_id=bvid,
                    url=f"https://www.bilibili.com/video/{bvid}", title=item.get("title", ""),
                    duration=float(item.get("duration", 0) or 0), page=page,
                    collection_id=f"bili-season-{season_id}",
                    collection_title=(block.get("meta") or {}).get("name", fallback_title),
                    extra={"bvid": bvid},
                ))
            if page >= int((block.get("page") or {}).get("total", 0) or 0):
                break
        return ParsedSource(
            videos, collection_id=f"bili-season-{season_id}",
            collection_title=fallback_title, total=len(videos),
        )

    # ---- subtitles ----------------------------------------------------------
    def fetch_subtitle(self, video: VideoRef) -> tuple[list[Segment], str]:
        if not self.settings.has_bili_auth:
            raise AuthRequired(
                "Bilibili subtitles require login; run `bili-login` (MCP `start_bili_login`) "
                "or set VS_BILI_COOKIES_FILE / VS_BILI_SESSDATA",
                platform="bilibili", reason="missing",
            )
        cid = video.cid or self._resolve_cid(video)
        if not cid:
            raise SubtitleNotFound("missing cid for subtitle lookup", key=video.key)
        base_params = {"bvid": video.extra.get("bvid", video.video_id.split("_p")[0]), "cid": cid}
        subtitles: list[dict] = []
        for endpoint, params in (
            (f"{BASE}/x/player/v2", base_params),
            (f"{BASE}/x/player/wbi/v2", self._safe_sign(base_params)),
            (f"{BASE}/x/player/wbi/v2", base_params),
        ):
            try:
                payload = self.client.get_json(endpoint, params=params, headers=self._headers())
            except SourceError:
                continue
            if payload.get("code") in (-101, -403):
                raise AuthRequired("SESSDATA invalid or expired", platform="bilibili", reason="invalid")
            if payload.get("code") != 0:
                continue
            subtitle_info = (payload.get("data") or {}).get("subtitle") or {}
            if subtitle_info.get("need_login_subtitle"):
                raise AuthRequired("Bilibili requires login for these subtitles",
                                   platform="bilibili", reason="invalid")
            subs = subtitle_info.get("subtitles") or []
            if subs:
                subtitles = subs
                break
        if not subtitles:
            return self._fetch_subtitle_via_ytdlp(video)

        # Bilibili's AI subtitle API rotates CDN URLs; some point at other
        # videos. Fetch TWICE via independent API calls and accept only when
        # both results agree (cue count + first cue). A stray caption almost
        # never repeats identically, so this catches both URL-path-strays and
        # same-path/wrong-content strays.
        results: list[tuple[tuple[int, str], list[Segment], str]] = []
        for _ in range(4):
            try:
                candidate = self._fetch_once(video, cid, base_params)
            except (SubtitleNotFound, SourceError):
                continue
            if candidate is None:
                continue
            segs, lang = candidate
            fingerprint = (len(segs), segs[0].text)
            matching = [r for r in results if r[0] == fingerprint]
            results.append((fingerprint, segs, lang))
            # Two agreeing samples confirm ownership; a stray caption will not
            # reproduce the same fingerprint twice.
            if matching:
                return matching[0][1], matching[0][2]
        if results:
            # No repetition observed. Every result passed the URL/cid guard,
            # so return the first rather than failing the whole video.
            return results[0][1], results[0][2]
        return self._fetch_subtitle_via_ytdlp(video)

    def _fetch_once(self, video: VideoRef, cid: str, base_params: dict) -> tuple[list[Segment], str] | None:
        """One independent player-API -> verified CDN URL -> captions fetch."""
        payload = self.client.get_json(
            f"{BASE}/x/player/wbi/v2",
            params=self._safe_sign(base_params), headers=self._headers(),
        )
        subs = ((payload.get("data") or {}).get("subtitle") or {}).get("subtitles") or []
        chosen = next((s for s in sorted(subs, key=_subtitle_rank)
                       if s.get("subtitle_url")), None)
        if not chosen:
            return None
        link = chosen["subtitle_url"]
        if link.startswith("//"):
            link = "https:" + link
        self._validate_subtitle_url(link, str(cid))
        if not self._subtitle_url_belongs_to(link, str(cid)):
            return None  # path points at someone else's caption
        raw = self.client.get_text(link, headers={"Referer": "https://www.bilibili.com/"})
        try:
            segments = parse_bili_json(raw)
        except (ValidationError, ValueError) as exc:
            raise SubtitleNotFound("unexpected subtitle payload", key=video.key) from exc
        return (segments, chosen.get("lan", "zh")) if segments else None

    @contextmanager
    def _ytdlp_cookies(self) -> Iterator[Path | None]:
        """Give yt-dlp a private copy because it writes back to its cookie file."""
        explicit = self.settings.effective_bili_cookies_file()
        if explicit is None or not explicit.is_file():
            explicit = None
        if explicit is None and not self.settings.bili_sessdata:
            yield None
            return
        with tempfile.TemporaryDirectory(prefix="vs-bili-") as tmp:
            cookie_path = Path(tmp) / "cookies.txt"
            try:
                if explicit is not None:
                    shutil.copyfile(explicit, cookie_path)
                else:
                    cookie_path.write_text(
                        "# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\t"
                        + self.settings.bili_sessdata + "\n",
                        encoding="utf-8",
                    )
            except OSError as exc:
                raise AuthRequired("unable to prepare Bilibili cookies for yt-dlp",
                                   platform="bilibili", reason="cookie_file") from exc
            yield cookie_path

    def _fetch_subtitle_via_ytdlp(self, video: VideoRef) -> tuple[list[Segment], str]:
        """Fallback when the player API returns no track / an empty auth_key URL."""
        workdir = self.settings.data_dir / "cache" / "subs" / re.sub(r"[^A-Za-z0-9_-]", "_", video.video_id)
        try:
            with self._ytdlp_cookies() as cookies_path:
                files = fetch_subtitle_files(self.settings, video.url, workdir, "ai-zh,zh-CN,zh-Hans,zh",
                                             cookies_file=cookies_path)
        except (SourceError, OSError) as exc:
            raise SubtitleNotFound("no subtitle via API or yt-dlp fallback",
                                   key=video.key, detail=str(exc)[:160]) from exc
        for path in files:
            try:
                segments = parse_auto(path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValidationError, ValueError):
                continue
            if segments:
                return segments, "ai-zh"
        raise SubtitleNotFound("yt-dlp produced no usable subtitle", key=video.key)

    @staticmethod
    def _subtitle_url_belongs_to(link: str, cid: str) -> bool:
        """Return True when a caption URL is anchored to `cid`.

        Bilibili AI subtitles (aisubtitle.hdslb.com) encode the cid in the URL
        path. The player API rotates these URLs and sometimes hands back a
        signed URL pointing at ANOTHER video's caption file; the path is the
        only reliable ownership signal. Manual subtitles hosted on
        i0.hdslb.com/bfs/subtitle do not carry cid, so those are not rejected.
        """
        path = urllib.parse.urlsplit(link).path
        if "ai_subtitle" in path:
            return str(cid) in path
        # Non-AI caption hosts may legitimately omit cid; trust the domain guard.
        return True

    @staticmethod
    def _validate_subtitle_url(link: str, cid: str) -> None:
        """CDN caption URLs generally do NOT contain the cid; never require it blindly."""
        parsed = urllib.parse.urlparse(link)
        host = (parsed.hostname or "").lower()
        trusted = host == "bilibili.com" or host.endswith((".bilibili.com", ".hdslb.com", ".biliapi.net"))
        if parsed.scheme not in ("http", "https") or not trusted:
            raise SourceError("subtitle URL is not a trusted Bilibili host", host=host)
        query_cid = urllib.parse.parse_qs(parsed.query).get("cid", [None])[0]
        if query_cid and str(query_cid) != str(cid):
            raise SourceError("subtitle cid mismatch (wrong track guard)", key=cid)

    def _safe_sign(self, params: dict) -> dict:
        try:
            return self._signed(params)
        except SourceError:
            return dict(params)

    def _resolve_cid(self, video: VideoRef) -> str:
        bvid = video.extra.get("bvid") or video.video_id.split("_p")[0]
        data = self._view({"bvid": bvid})
        return str(data.get("cid", ""))

    @staticmethod
    def _wav_duration(path: Path) -> float:
        try:
            with wave.open(str(path), "rb") as handle:
                rate = handle.getframerate()
                return handle.getnframes() / float(rate) if rate else 0.0
        except (OSError, EOFError, wave.Error):
            return 0.0

    # ---- audio --------------------------------------------------------------
    def fetch_audio(self, video: VideoRef, dest: Path) -> Path:
        extra = ["--add-header", "Referer:https://www.bilibili.com/"]
        with self._ytdlp_cookies() as cookies_path:
            wav = download_audio(self.settings, video.url, dest,
                                 extra_args=extra, cookies_file=cookies_path)
        # Guard against silently ingesting a short preview clip for charging/VIP videos.
        if video.duration >= 180:
            actual = self._wav_duration(wav)
            if 0 < actual < video.duration * 0.5 and (video.duration - actual) >= 60:
                raise AuthRequired(
                    "downloaded Bilibili audio looks like a preview clip; provide fresh full "
                    "VS_BILI_COOKIES_FILE and confirm your account has charging/VIP access",
                    platform="bilibili", reason="preview_only",
                    expected_seconds=round(video.duration, 1), actual_seconds=round(actual, 1),
                )
        return wav


def _subtitle_rank(item: dict) -> int:
    lan = (item.get("lan") or "").lower()
    if lan in ("zh-cn", "zh-hans") and not item.get("ai_type"):
        return 0
    if lan == "ai-zh":
        return 1
    if lan.startswith("zh"):
        return 2
    return 3
