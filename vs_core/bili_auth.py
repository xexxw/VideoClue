"""Bilibili official QR-code login + pure-stdlib QR encoder (PNG & terminal ASCII)."""
from __future__ import annotations

import hashlib
import http.cookiejar
import json
import struct
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path
from typing import Any

from .config import Settings
from .errors import SourceError, ValidationError

PASSPORT_BASE = "https://passport.bilibili.com"
_QR_GENERATE_URL = f"{PASSPORT_BASE}/x/passport-login/web/qrcode/generate"
_QR_POLL_URL = f"{PASSPORT_BASE}/x/passport-login/web/qrcode/poll"

# ---- Pure-stdlib ISO/IEC 18004 QR Code encoder (Byte mode, EC Level L, v1-v10) ----
# (version, total_data_cw, ec_cw_per_block, g1_blocks, g1_data_cw, g2_blocks, g2_data_cw, align_centers)
_QR_VERSIONS: tuple[tuple[int, int, int, int, int, int, int, tuple[int, ...]], ...] = (
    (1, 19, 7, 1, 19, 0, 0, ()),
    (2, 34, 10, 1, 34, 0, 0, (6, 18)),
    (3, 55, 15, 1, 55, 0, 0, (6, 22)),
    (4, 80, 20, 1, 80, 0, 0, (6, 26)),
    (5, 108, 26, 1, 108, 0, 0, (6, 30)),
    (6, 136, 18, 2, 68, 0, 0, (6, 34)),
    (7, 156, 20, 2, 78, 0, 0, (6, 22, 38)),
    (8, 194, 24, 2, 97, 0, 0, (6, 24, 42)),
    (9, 232, 30, 2, 116, 0, 0, (6, 26, 46)),
    (10, 274, 18, 2, 68, 2, 69, (6, 28, 50)),
)
_VERSION_INFO_BITS = {7: 0x07C94, 8: 0x085BC, 9: 0x09A99, 10: 0x0A4D3}


def _gf_mul(a: int, b: int) -> int:
    res = 0
    for _ in range(8):
        if b & 1:
            res ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1D
        b >>= 1
    return res


def _rs_remainder(data: bytes | list[int], degree: int) -> list[int]:
    gen = [1]
    root = 1
    for _ in range(degree):
        nxt = [0] * (len(gen) + 1)
        for i, coeff in enumerate(gen):
            nxt[i] ^= coeff
            nxt[i + 1] ^= _gf_mul(coeff, root)
        gen = nxt
        root = _gf_mul(root, 2)
    rem = [0] * degree
    for byte in data:
        factor = byte ^ rem[0]
        rem = rem[1:] + [0]
        if factor:
            for i in range(degree):
                rem[i] ^= _gf_mul(gen[i + 1], factor)
    return rem


def _format_bits(mask: int) -> int:
    data = (0b01 << 3) | (mask & 0b111)  # EC Level L = 01
    rem = data << 10
    for shift in range(4, -1, -1):
        if rem & (1 << (shift + 10)):
            rem ^= 0x537 << shift
    return ((data << 10) | rem) ^ 0x5412


def _mask_bit(mask: int, r: int, c: int) -> bool:
    if mask == 0:
        return (r + c) % 2 == 0
    if mask == 1:
        return r % 2 == 0
    if mask == 2:
        return c % 3 == 0
    if mask == 3:
        return (r + c) % 3 == 0
    if mask == 4:
        return (r // 2 + c // 3) % 2 == 0
    if mask == 5:
        return ((r * c) % 2 + (r * c) % 3) == 0
    if mask == 6:
        return ((r * c) % 2 + (r * c) % 3) % 2 == 0
    return ((r + c) % 2 + (r * c) % 3) % 2 == 0


def encode_qr_matrix(text: str) -> list[list[bool]]:
    """Encode UTF-8 text into a QR boolean matrix (True = dark module)."""
    payload = text.encode("utf-8")
    chosen = None
    for spec in _QR_VERSIONS:
        ver, total_cw = spec[0], spec[1]
        cc_bits = 8 if ver <= 9 else 16
        max_bytes = (total_cw * 8 - 4 - cc_bits) // 8
        if len(payload) <= max_bytes:
            chosen = spec
            break
    if chosen is None:
        raise ValidationError("QR payload too long for versions 1-10", bytes=len(payload))

    ver, total_cw, ec_cw, g1_cnt, g1_cw, g2_cnt, g2_cw, centers = chosen
    cc_bits = 8 if ver <= 9 else 16

    bits: list[int] = []

    def push(val: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push(0b0100, 4)  # Byte mode
    push(len(payload), cc_bits)
    for b in payload:
        push(b, 8)
    cap_bits = total_cw * 8
    push(0, min(4, cap_bits - len(bits)))
    while len(bits) % 8:
        bits.append(0)
    codewords = [
        int("".join(str(b) for b in bits[i : i + 8]), 2)
        for i in range(0, len(bits), 8)
    ]
    pad = (0xEC, 0x11)
    idx = 0
    while len(codewords) < total_cw:
        codewords.append(pad[idx & 1])
        idx += 1

    # Split blocks & compute RS EC
    blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    pos = 0
    for count, width in ((g1_cnt, g1_cw), (g2_cnt, g2_cw)):
        for _ in range(count):
            blk = codewords[pos : pos + width]
            pos += width
            blocks.append(blk)
            ec_blocks.append(_rs_remainder(blk, ec_cw))

    stream: list[int] = []
    max_data_len = max(len(b) for b in blocks)
    for i in range(max_data_len):
        for blk in blocks:
            if i < len(blk):
                stream.append(blk[i])
    for i in range(ec_cw):
        for eblk in ec_blocks:
            stream.append(eblk[i])

    data_bits: list[bool] = []
    for cw in stream:
        for shift in range(7, -1, -1):
            data_bits.append(bool((cw >> shift) & 1))

    size = 17 + 4 * ver
    grid: list[list[bool]] = [[False] * size for _ in range(size)]
    reserved: list[list[bool]] = [[False] * size for _ in range(size)]

    def set_fn(r: int, c: int, dark: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            grid[r][c] = dark
            reserved[r][c] = True

    # Finder patterns + separators
    for fr, fc in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = fr + dr, fc + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    dark = in_outer and (
                        dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4)
                    )
                    set_fn(r, c, dark)

    # Alignment patterns
    for ar in centers:
        for ac in centers:
            if reserved[ar][ac]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    set_fn(ar + dr, ac + dc, max(abs(dr), abs(dc)) != 1)

    # Timing patterns
    for i in range(8, size - 8):
        if not reserved[6][i]:
            set_fn(6, i, i % 2 == 0)
        if not reserved[i][6]:
            set_fn(i, 6, i % 2 == 0)

    # Dark module & reserve format info areas
    set_fn(size - 8, 8, True)
    for i in range(9):
        if i != 6:
            reserved[8][i] = True
            reserved[i][8] = True
    for i in range(8):
        reserved[8][size - 1 - i] = True
        reserved[size - 1 - i][8] = True

    # Version info (v7+)
    if ver in _VERSION_INFO_BITS:
        vbits = _VERSION_INFO_BITS[ver]
        for i in range(18):
            dark = bool((vbits >> i) & 1)
            r, c = i // 3, size - 11 + (i % 3)
            set_fn(r, c, dark)
            set_fn(c, r, dark)

    # Place data bits in zig-zag columns
    bit_i = 0
    up = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if up else range(size)
        for row in rows:
            for dc in (0, -1):
                c = col + dc
                if not reserved[row][c]:
                    grid[row][c] = data_bits[bit_i] if bit_i < len(data_bits) else False
                    bit_i += 1
        col -= 2
        up = not up

    def apply_mask(mask: int) -> list[list[bool]]:
        out = [
            [
                (not grid[r][c]) if (not reserved[r][c] and _mask_bit(mask, r, c)) else grid[r][c]
                for c in range(size)
            ]
            for r in range(size)
        ]
        fb = _format_bits(mask)
        for i in range(6):
            bit = bool((fb >> (14 - i)) & 1)
            out[8][i] = bit
            out[size - 1 - i][8] = bit
        out[8][7] = bool((fb >> 8) & 1)
        out[8][8] = bool((fb >> 7) & 1)
        out[7][8] = bool((fb >> 6) & 1)
        for i in range(6):
            out[5 - i][8] = bool((fb >> (5 - i)) & 1)
        out[size - 7][8] = bool((fb >> 8) & 1)
        for i in range(8):
            out[8][size - 8 + i] = bool((fb >> (7 - i)) & 1)
        return out

    def penalty(mat: list[list[bool]]) -> int:
        score = 0
        for line in mat + [[mat[r][c] for r in range(size)] for c in range(size)]:
            run = 1
            for i in range(1, size):
                if line[i] == line[i - 1]:
                    run += 1
                else:
                    if run >= 5:
                        score += 3 + (run - 5)
                    run = 1
            if run >= 5:
                score += 3 + (run - 5)
        for r in range(size - 1):
            for c in range(size - 1):
                if mat[r][c] == mat[r][c + 1] == mat[r + 1][c] == mat[r + 1][c + 1]:
                    score += 3
        dark = sum(cell for row in mat for cell in row)
        score += abs(dark * 100 // (size * size) - 50) // 5 * 10
        return score

    best_mat = min((apply_mask(m) for m in range(8)), key=penalty)
    return best_mat


def render_qr_ascii(matrix: list[list[bool]], border: int = 2) -> str:
    """Render a compact terminal QR code using Unicode half-blocks (2 rows per line)."""
    size = len(matrix)
    padded_w = size + border * 2
    padded = (
        [[False] * padded_w for _ in range(border)]
        + [[False] * border + row + [False] * border for row in matrix]
        + [[False] * padded_w for _ in range(border)]
    )
    if len(padded) % 2:
        padded.append([False] * padded_w)
    lines: list[str] = []
    for r in range(0, len(padded), 2):
        chars: list[str] = []
        for c in range(padded_w):
            top, bot = padded[r][c], padded[r + 1][c]
            # White background = True light module -> inverted for dark terminals?
            # Standard terminals are dark; invert so light border is white blocks (█).
            if top and bot:
                chars.append(" ")
            elif top and not bot:
                chars.append("▄")
            elif not top and bot:
                chars.append("▀")
            else:
                chars.append("█")
        lines.append("".join(chars))
    return "\n".join(lines)


def render_qr_png(matrix: list[list[bool]], scale: int = 8, border: int = 4) -> bytes:
    """Encode QR matrix as a grayscale 8-bit PNG using only stdlib zlib + struct."""
    size = len(matrix)
    dim = (size + border * 2) * scale
    raw = bytearray()
    for pr in range(dim):
        raw.append(0)  # PNG filter type 0 (None)
        mr = pr // scale - border
        for pc in range(dim):
            mc = pc // scale - border
            dark = 0 <= mr < size and 0 <= mc < size and matrix[mr][mc]
            raw.append(0 if dark else 255)

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", dim, dim, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b"")


# ---- Bilibili Passport QR Login API ----

def _headers(settings: Settings) -> dict[str, str]:
    return {
        "User-Agent": settings.user_agent,
        "Referer": "https://www.bilibili.com/",
        "Origin": "https://www.bilibili.com",
    }


def _netscape_line(domain: str, name: str, value: str, expires: int = 0, secure: bool = False, httponly: bool = False) -> str:
    dom = domain if domain.startswith(".") else "." + domain.lstrip(".")
    prefix = "#HttpOnly_" if httponly else ""
    return f"{prefix}{dom}\tTRUE\t/\t{'TRUE' if secure else 'FALSE'}\t{int(expires or 0)}\t{name}\t{value}"


def save_bili_cookies(path: Path, cookies: dict[str, tuple[str, int, bool]]) -> Path:
    """Persist Bilibili cookies in Netscape format with 0600 permissions (never prints values)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Netscape HTTP Cookie File", "# Generated by VideoClue bili-login"]
    for name in sorted(cookies):
        value, expires, httponly = cookies[name]
        if not name or not value:
            continue
        lines.append(_netscape_line(".bilibili.com", name, value, expires=expires, secure=True, httponly=httponly))
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        tmp = Path(handle.name)
    try:
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def qr_path_for_key(settings: Settings, key: str) -> Path:
    digest = hashlib.sha256(key.encode()).hexdigest()[:20]
    return settings.data_dir / f"bili_login_{digest}.png"


def start_qr_login(settings: Settings, qr_image_path: Path | None = None) -> dict[str, Any]:
    """Request a Bilibili login QR code and render both PNG image and terminal ASCII."""
    req = urllib.request.Request(_QR_GENERATE_URL, headers=_headers(settings))
    try:
        with urllib.request.urlopen(req, timeout=settings.http_timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        raise SourceError("failed to request Bilibili login QR code", detail=str(exc)[:200]) from exc

    if payload.get("code") != 0 or not isinstance(payload.get("data"), dict):
        raise SourceError(
            "Bilibili QR generate API error",
            upstream_code=payload.get("code"),
            upstream_message=payload.get("message"),
        )
    data = payload["data"]
    qr_url = str(data.get("url") or "").strip()
    qrcode_key = str(data.get("qrcode_key") or "").strip()
    if not qr_url or not qrcode_key:
        raise SourceError("Bilibili QR generate API returned empty url/qrcode_key")

    matrix = encode_qr_matrix(qr_url)
    target = qr_image_path or qr_path_for_key(settings, qrcode_key)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(render_qr_png(matrix))
    return {
        "qrcode_key": qrcode_key,
        "qr_url": qr_url,
        "qr_image": str(target.resolve()),
        "qr_ascii": render_qr_ascii(matrix),
        "expires_in_seconds": 180,
        "message": "请用手机 B站 App 扫描二维码并确认登录，随后轮询 poll_bili_login 完成保存。",
    }


def _extract_cookies(jar: http.cookiejar.CookieJar, callback_url: str) -> dict[str, tuple[str, int, bool]]:
    found: dict[str, tuple[str, int, bool]] = {}
    for cookie in jar:
        dom = (cookie.domain or "").lstrip(".").lower()
        if dom == "bilibili.com" or dom.endswith(".bilibili.com"):
            httponly = bool(cookie._rest and any(k.lower() == "httponly" for k in cookie._rest))
            found[cookie.name] = (cookie.value or "", int(cookie.expires or 0), httponly)
    if callback_url:
        parsed = urllib.parse.urlparse(callback_url)
        qs = urllib.parse.parse_qs(parsed.query)
        exp_raw = (qs.get("Expires") or ["0"])[0]
        try:
            exp = int(exp_raw)
        except ValueError:
            exp = 0
        for key in ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid"):
            vals = qs.get(key)
            if vals and vals[0] and key not in found:
                found[key] = (vals[0], exp, key == "SESSDATA")
    return found


def poll_qr_login(
    settings: Settings,
    qrcode_key: str,
    *,
    wait_seconds: int = 0,
    cookie_dest: Path | None = None,
) -> dict[str, Any]:
    """Poll Bilibili QR login status; when confirmed, save Netscape cookies and remove temp QR PNG."""
    key = (qrcode_key or "").strip()
    if not key:
        raise ValidationError("qrcode_key is required")
    wait = max(0, min(int(wait_seconds or 0), 30))
    deadline = time.monotonic() + wait

    while True:
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        url = f"{_QR_POLL_URL}?{urllib.parse.urlencode({'qrcode_key': key})}"
        req = urllib.request.Request(url, headers=_headers(settings))
        try:
            with opener.open(req, timeout=settings.http_timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            raise SourceError("failed to poll Bilibili QR login status", detail=str(exc)[:200]) from exc

        if payload.get("code") != 0 or not isinstance(payload.get("data"), dict):
            raise SourceError(
                "Bilibili QR poll API error",
                upstream_code=payload.get("code"),
                upstream_message=payload.get("message"),
            )
        data = payload["data"]
        poll_code = int(data.get("code", -1))
        if poll_code == 0:
            cookies = _extract_cookies(jar, str(data.get("url") or ""))
            if "SESSDATA" not in cookies:
                raise SourceError("Bilibili login succeeded but SESSDATA cookie was missing")
            dest = cookie_dest or settings.default_bili_cookies_path
            saved = save_bili_cookies(dest, cookies)
            qr_path_for_key(settings, key).unlink(missing_ok=True)
            active_file = settings.effective_bili_cookies_file()
            uid = cookies.get("DedeUserID", ("", 0, False))[0]
            return {
                "status": "confirmed",
                "authenticated": True,
                "uid": uid or None,
                "saved_to": str(saved.resolve()),
                "cookie_names": sorted(cookies),
                "active": bool(active_file and active_file.resolve() == saved.resolve()),
                "message": "扫码凭据已保存。若配置了外部 Cookie 文件，该文件优先。",
            }
        if poll_code == 86038:
            qr_path_for_key(settings, key).unlink(missing_ok=True)
            return {"status": "expired", "authenticated": False, "message": "二维码已过期，请重新调用 start_bili_login。"}
        status = "scanned" if poll_code == 86090 else "waiting"
        if time.monotonic() >= deadline:
            return {
                "status": status,
                "authenticated": False,
                "message": "已扫码，请在手机端点击确认。" if status == "scanned" else "等待手机 B站 App 扫码。",
            }
        time.sleep(2.0)
