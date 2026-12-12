"""Single source of truth for configuration. All values come from the environment."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .asr_profiles import PROFILES
from .errors import ConfigError, VideoSeekError

_PACKAGE_ROOT = Path(__file__).resolve().parent.parent
_SOURCE_CHECKOUT = (_PACKAGE_ROOT / "workbuddy_launch.py").is_file()
ROOT = _PACKAGE_ROOT if _SOURCE_CHECKOUT else Path.cwd()


def _default_data_dir() -> Path:
    return ROOT / "data" if _SOURCE_CHECKOUT else Path.home() / ".videoclue"


def _database_path(data_dir: Path) -> Path:
    return data_dir / "videoclue.db"


DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def _get(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _int(name: str, default: int) -> int:
    raw = _get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer", value=raw) from exc


_ENV_ASSIGN = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def load_dotenv(path: Path | None = None) -> int:
    """Load a minimal .env file (stdlib only). Existing environment variables always win."""
    file = Path(path) if path else ROOT / ".env"
    try:
        lines = file.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return 0
    loaded = 0
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _ENV_ASSIGN.match(line)
        if not match:
            continue
        key, raw = match.group(1), match.group(2).strip()
        if key in os.environ:  # shell env has precedence over the file
            continue
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
            value = raw[1:-1]
            if raw[0] == '"':
                value = value.replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"')
        else:
            value = raw.split(" #", 1)[0].strip()
        os.environ[key] = value
        loaded += 1
    return loaded


def dotenv_path() -> Path | None:
    path = ROOT / ".env"
    return path if path.is_file() else None


@dataclass(frozen=True)
class Settings:
    root: Path
    data_dir: Path
    db_path: Path
    host: str
    port: int
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    llm_timeout: int
    llm_mode: str
    llm_bridge_dir: Path
    llm_bridge_timeout: int
    asr_engine: str
    asr_model: str
    asr_python: str
    asr_whisper_model: str
    asr_device: str
    asr_base_url: str
    asr_api_key: str
    asr_max_mb: int
    asr_split_minutes: int
    bili_sessdata: str
    yt_cookies_file: str
    ytdlp_bin: str
    ffmpeg_bin: str
    http_timeout: int
    user_agent: str

    bili_cookies_file: str = ""

    asr_profile: str = "auto"
    qwen_python: str = ""
    qwen_mlx_model: str = ""
    qwen_mlx_aligner: str = ""
    qwen_onnx_dir: str = ""
    crisp_bin: str = "crispasr"
    crisp_gpu: str = "cuda"
    crisp_model: str = PROFILES["windows-nvidia"]["model"]
    crisp_quant: str = PROFILES["windows-nvidia"]["quant"]
    crisp_aligner: str = PROFILES["windows-nvidia"]["aligner"]
    crisp_cache: str = ""
    ytdlp_js_runtime: str = ""
    asr_allow_cloud_auto: bool = False
    asr_mlx_model: str = "mlx-community/whisper-large-v3-turbo"
    asr_faster_model: str = "small"
    asr_faster_device: str = "cpu"
    asr_threads: int = 4
    asr_timeout: int = 3600

    @property
    def is_bridge_llm(self) -> bool:
        return self.llm_mode in {"agent", "bridge", "workbuddy"}

    @property
    def has_llm(self) -> bool:
        if self.is_bridge_llm:
            return True  # the connected MCP agent is the LLM backend
        return bool(self.llm_base_url and self.llm_api_key and self.llm_model)

    @property
    def default_bili_cookies_path(self) -> Path:
        return self.data_dir / "bili_cookies.txt"

    def effective_bili_cookies_file(self) -> Path | None:
        """Return explicit VS_BILI_COOKIES_FILE if present, else auto-discovered data/bili_cookies.txt."""
        if self.bili_cookies_file:
            explicit = Path(self.bili_cookies_file).expanduser()
            if explicit.is_file():
                return explicit
        default = self.default_bili_cookies_path
        return default if default.is_file() else None

    @property
    def has_bili_auth(self) -> bool:
        return bool(self.bili_sessdata) or self.effective_bili_cookies_file() is not None

    def bili_cookie_header(self) -> str:
        """Build a Bilibili Cookie header from VS_BILI_COOKIES_FILE / data/bili_cookies.txt or VS_BILI_SESSDATA."""
        pairs: dict[str, str] = {}
        cookie_path = self.effective_bili_cookies_file()
        if cookie_path is not None:
            try:
                for raw in cookie_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                    line = raw.strip()
                    if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
                        continue
                    if line.startswith("#HttpOnly_"):
                        line = line[len("#HttpOnly_"):]
                    parts = line.split("\t")
                    if len(parts) < 7:
                        continue
                    domain = parts[0].lstrip(".").lower()
                    if domain == "bilibili.com" or domain.endswith(".bilibili.com"):
                        name, val = parts[5].strip(), parts[6].strip()
                        if name and val:
                            pairs[name] = val
            except OSError:
                pass
        if self.bili_sessdata and "SESSDATA" not in pairs:
            pairs["SESSDATA"] = self.bili_sessdata
        return "; ".join(f"{k}={v}" for k, v in pairs.items())

    @property
    def has_cloud_asr(self) -> bool:
        return bool(self.asr_base_url and self.asr_api_key and self.asr_model)

    def capabilities(self) -> dict:
        return {
            "bilibili_subtitle_auth": self.has_bili_auth,
            "llm_summary": self.has_llm,
            "llm_mode": self.llm_mode,
            "llm_bridge_dir": str(self.llm_bridge_dir),
            "cloud_asr": self.has_cloud_asr,
            "local_asr_engine": self.asr_engine,
            "asr_profile": self.asr_profile,
            "asr_python": self.asr_python or None,
            "asr_whisper_model": self.asr_whisper_model,
            "asr_mlx_model": self.asr_mlx_model,
            "asr_faster_model": self.asr_faster_model,
            "asr_faster_device": self.asr_faster_device,
            "asr_threads": self.asr_threads,
            "asr_timeout": self.asr_timeout,
            "asr_device": self.asr_device,
            "asr_base_url": self.asr_base_url,
            "asr_max_mb": self.asr_max_mb,
            "asr_split_minutes": self.asr_split_minutes,
            "yt_dlp": bool(shutil.which(self.ytdlp_bin)),
            "ffmpeg": bool(shutil.which(self.ffmpeg_bin)),
        }

    def validate(self) -> list[str]:
        """Fail fast on fatal misconfiguration; return warnings for optional features."""
        if self.port < 1 or self.port > 65535:
            raise ConfigError("VS_PORT out of range", port=self.port)
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ConfigError("data directory is not writable", path=str(self.data_dir)) from exc
        if self.asr_python and not Path(self.asr_python).is_file():
            raise ConfigError("VS_ASR_PYTHON does not point to a file", path=self.asr_python)
        if self.qwen_python and not Path(self.qwen_python).is_file():
            raise ConfigError("VS_QWEN_PYTHON does not point to a file", path=self.qwen_python)
        if self.asr_profile not in {*PROFILES, "auto"}:
            raise ConfigError("VS_ASR_PROFILE invalid", value=self.asr_profile)
        if self.llm_mode not in {"direct", "agent", "bridge", "workbuddy"}:
            raise ConfigError("VS_LLM_MODE invalid", value=self.llm_mode)
        if self.asr_engine not in {"auto", "off", "faster-whisper",
                                   "mlx-whisper", "openai",
                                   "qwen-mlx", "qwen-onnx", "qwen-crisp"}:
            raise ConfigError("VS_ASR_ENGINE invalid", value=self.asr_engine)
        if self.is_bridge_llm:
            try:
                self.llm_bridge_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise ConfigError("LLM bridge directory is not writable",
                                  path=str(self.llm_bridge_dir)) from exc
        if self.asr_max_mb < 1 or self.asr_split_minutes < 0:
            raise ConfigError("VS_ASR_MAX_MB must be >= 1 and VS_ASR_SPLIT_MINUTES >= 0")
        if self.crisp_gpu not in {"cpu", "cuda", "metal", "vulkan"}:
            raise ConfigError("VS_CRISP_GPU must be cpu, cuda, metal or vulkan")
        if self.asr_faster_device not in {"cpu", "cuda"}:
            raise ConfigError("VS_FASTER_DEVICE must be cpu or cuda")
        if not 1 <= self.asr_threads <= 32:
            raise ConfigError("VS_ASR_THREADS out of range (1..32)")
        for name, value in (("VS_ASR_TIMEOUT", self.asr_timeout),
                            ("VS_LLM_TIMEOUT", self.llm_timeout),
                            ("VS_LLM_BRIDGE_TIMEOUT", self.llm_bridge_timeout),
                            ("VS_HTTP_TIMEOUT", self.http_timeout)):
            if value < 1 or value > 86400:
                raise ConfigError(f"{name} out of range (1..86400)", value=value)

        warnings: list[str] = []
        if not self.has_llm:
            warnings.append("LLM not configured: summary/chat endpoints will be disabled")
        elif self.is_bridge_llm:
            warnings.append(f"LLM mode={self.llm_mode}: reply via the MCP tool llm_reply "
                            f"(bridge: {self.llm_bridge_dir})")
        if self.asr_engine == "openai" and not self.has_cloud_asr:
            warnings.append("cloud ASR not configured: set VS_ASR_BASE_URL / VS_ASR_API_KEY")
        if not self.has_bili_auth:
            warnings.append("Configure VS_BILI_COOKIES_FILE or VS_BILI_SESSDATA for Bilibili official subtitles")
        if not shutil.which(self.ytdlp_bin):
            warnings.append("yt-dlp not found: YouTube/playlist support disabled")
        if not shutil.which(self.ffmpeg_bin):
            warnings.append("ffmpeg not found: audio extraction for ASR disabled")
        return warnings


def _binary(variable: str, name: str, *venv_bins: Path) -> str:
    explicit = _get(variable)
    if explicit:
        return explicit
    exe = name + (".exe" if os.name == "nt" else "")
    path = shutil.which(name)
    candidates = [ROOT / "bin" / exe, ROOT / "bin" / "crispasr" / exe, Path(sys.executable).parent / exe]
    if sys.platform == "darwin":
        candidates.extend(Path(folder) / exe for folder in ("/opt/homebrew/bin", "/usr/local/bin"))
    managed = next((str(folder / exe) for folder in venv_bins if (folder / exe).is_file()), None)
    return managed or path or next((str(p) for p in candidates if p.is_file()), name)


def load_settings() -> Settings:
    load_dotenv()
    data_dir = Path(_get("VS_DATA_DIR", str(_default_data_dir()))).expanduser().resolve()
    llm_base_url = _get("VS_LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    llm_api_key = _get("VS_LLM_API_KEY")
    llm_timeout = _int("VS_LLM_TIMEOUT", 120)
    llm_mode = _get("VS_LLM_MODE", "direct").lower()
    asr_env = ROOT / ".venv-asr" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    qwen_env = ROOT / ".venv-asr-qwen" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    model_root = ROOT / ".models" if _SOURCE_CHECKOUT else data_dir / "models"
    asr_url = (_get("VS_ASR_BASE_URL") or llm_base_url).rstrip("/")
    asr_key = _get("VS_ASR_API_KEY")
    settings = Settings(
        root=ROOT,
        data_dir=data_dir,
        db_path=_database_path(data_dir),
        host=_get("VS_HOST", "127.0.0.1"),
        port=_int("VS_PORT", 8765),
        llm_base_url=llm_base_url,
        llm_api_key=llm_api_key,
        llm_model=_get("VS_LLM_MODEL", "gpt-4o-mini"),
        llm_timeout=llm_timeout,
        llm_mode=llm_mode,
        llm_bridge_dir=Path(_get("VS_LLM_BRIDGE_DIR") or str(data_dir / "llm_bridge")).expanduser().resolve(),
        llm_bridge_timeout=_int("VS_LLM_BRIDGE_TIMEOUT", llm_timeout),
        asr_engine=_get("VS_ASR_ENGINE", "auto").lower(),
        asr_profile=_get("VS_ASR_PROFILE", "auto").lower(),
        qwen_python=_get("VS_QWEN_PYTHON") or (str(qwen_env) if qwen_env.is_file() else ""),
        qwen_mlx_model=_get("VS_QWEN_MLX_MODEL", str(model_root / "qwen3-asr-1.7b-mlx")),
        qwen_mlx_aligner=_get("VS_QWEN_MLX_ALIGNER", str(model_root / "qwen3-forced-aligner-mlx")),
        qwen_onnx_dir=_get("VS_QWEN_ONNX_DIR", str(model_root / "qwen3-asr-0.6b-onnx")),
        crisp_bin=_binary("VS_CRISP_BIN", "crispasr", qwen_env.parent),
        crisp_gpu=_get("VS_CRISP_GPU", "cuda").lower(),
        crisp_model=_get("VS_CRISP_MODEL", PROFILES["windows-nvidia"]["model"]),
        crisp_quant=_get("VS_CRISP_QUANT", PROFILES["windows-nvidia"]["quant"]),
        crisp_aligner=_get("VS_CRISP_ALIGNER", PROFILES["windows-nvidia"]["aligner"]),
        crisp_cache=_get("VS_CRISP_CACHE", str(model_root / "crispasr")),
        asr_model=_get("VS_ASR_MODEL", "whisper-1" if asr_url == "https://api.openai.com/v1"
                       else "whisper-large-v3-turbo"),
        asr_python=_get("VS_ASR_PYTHON") or (str(asr_env) if asr_env.is_file() else ""),
        asr_allow_cloud_auto=bool(asr_key),
        asr_mlx_model=_get("VS_MLX_MODEL", "mlx-community/whisper-large-v3-turbo"),
        asr_faster_model=_get("VS_FASTER_MODEL", "small"),
        asr_faster_device=_get("VS_FASTER_DEVICE", "cpu").lower(),
        asr_threads=_int("VS_ASR_THREADS", min(4, os.cpu_count() or 1)),
        asr_timeout=_int("VS_ASR_TIMEOUT", 3600),
        asr_whisper_model=_get("VS_WHISPER_MODEL", "medium"),
        asr_device=_get("VS_WHISPER_DEVICE", "cuda"),
        asr_base_url=asr_url,
        asr_api_key=asr_key or (llm_api_key if asr_url == llm_base_url else ""),
        asr_max_mb=_int("VS_ASR_MAX_MB", 25),
        asr_split_minutes=_int("VS_ASR_SPLIT_MINUTES", 12),
        bili_sessdata=_get("VS_BILI_SESSDATA"),
        bili_cookies_file=_get("VS_BILI_COOKIES_FILE"),
        yt_cookies_file=_get("VS_YT_COOKIES_FILE"),
        ytdlp_bin=_binary("VS_YTDLP_BIN", "yt-dlp", qwen_env.parent, asr_env.parent),
        ytdlp_js_runtime=_get("VS_YTDLP_JS_RUNTIME"),
        ffmpeg_bin=_binary("VS_FFMPEG_BIN", "ffmpeg", asr_env.parent),
        http_timeout=_int("VS_HTTP_TIMEOUT", 20),
        user_agent=_get("VS_USER_AGENT", DEFAULT_UA),
    )
    settings.validate()
    return settings


def probe_environment(settings: Settings, online: bool = False) -> dict:
    """Actively verify what actually works. Never returns or logs credentials."""
    checks: dict[str, dict] = {}
    hints: list[str] = []

    def record(name: str, ok: bool, detail: str = "") -> None:
        checks[name] = {"ok": bool(ok), "detail": detail}

    for name, binary in (("yt_dlp", settings.ytdlp_bin), ("ffmpeg", settings.ffmpeg_bin)):
        path = shutil.which(binary)
        ok, detail = False, "not found on PATH"
        if path:
            try:
                flag = "-version" if name == "ffmpeg" else "--version"
                proc = subprocess.run([path, flag], capture_output=True, text=True,
                                      encoding="utf-8", errors="replace", timeout=8)
                lines = (proc.stdout or proc.stderr).strip().splitlines()
                ok = proc.returncode == 0
                detail = lines[0][:120] if lines else f"exit {proc.returncode}"
            except (OSError, subprocess.SubprocessError):
                detail = "version probe failed"
        record(name, ok, detail)
        if not ok:
            env_name = "VS_YTDLP_BIN" if name == "yt_dlp" else "VS_FFMPEG_BIN"
            hints.append(f"install {binary} or set {env_name} to its absolute path")

    try:
        from .asr import select_engine  # deferred: asr imports config
        if settings.asr_engine == "off":
            record("asr_engine", True, "disabled by configuration")
        else:
            engine = select_engine(settings, "auto")
            engine.probe()
            record("asr_engine", True, f"selected: {engine.name}; model inference requires a media test")
            checks["asr_engine"]["engine"] = engine.name
    except Exception as exc:
        detail = exc.context.get("detail") if isinstance(exc, VideoSeekError) else None
        record("asr_engine", False, f"{exc}: {detail}"[:330] if detail else str(exc)[:330])
        hints.append("Set up the selected ASR profile using docs/asr-profiles.md, or use VS_ASR_ENGINE=off for subtitles only")

    if not settings.has_llm:
        record("llm_endpoint", False, "VS_LLM_API_KEY not set")
        hints.append("set VS_LLM_API_KEY (any OpenAI-compatible endpoint) to enable summaries and Q&A")
    elif settings.is_bridge_llm:
        record("llm_endpoint", True, f"Agent bridge configured ({settings.llm_mode}); verify via the MCP start/reply/poll flow")
    elif not online:
        record("llm_endpoint", True, "configured; not probed (use --online)")
    else:
        req = urllib.request.Request(
            f"{settings.llm_base_url}/models",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                record("llm_endpoint", True, f"GET /models -> {resp.status}")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                record("llm_endpoint", True, "GET /models -> 404 (reachable; no models route)")
            else:
                record("llm_endpoint", False, f"GET /models -> {exc.code}")
                hints.append("LLM credential rejected or endpoint error: check VS_LLM_API_KEY / VS_LLM_BASE_URL")
        except (OSError, urllib.error.URLError) as exc:
            record("llm_endpoint", False, str(exc)[:140])
            hints.append("LLM endpoint unreachable: check VS_LLM_BASE_URL and network")

    if not settings.has_bili_auth:
        record("bili_login", False, "VS_BILI_COOKIES_FILE or VS_BILI_SESSDATA required")
        hints.append("Configure a Netscape cookie file or a browser SESSDATA cookie for Bilibili subtitles")
    elif not online:
        record("bili_login", True, "configured; not probed (use --online)")
    else:
        req = urllib.request.Request(
            "https://api.bilibili.com/x/web-interface/nav",
            headers={"Cookie": settings.bili_cookie_header(),
                     "User-Agent": settings.user_agent},
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            logged = bool((data.get("data") or {}).get("isLogin"))
            record("bili_login", logged, "isLogin=True" if logged else "SESSDATA expired or invalid")
            if not logged:
                hints.append("refresh VS_BILI_COOKIES_FILE or VS_BILI_SESSDATA from a logged-in browser")
        except (OSError, urllib.error.URLError, ValueError) as exc:
            record("bili_login", False, str(exc)[:140])
            hints.append("Bilibili nav probe failed: check network / cookie")

    return {"checks": checks, "hints": list(dict.fromkeys(hints)), "online": online}
