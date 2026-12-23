"""Safely publish PaperBanana figures (static infographics, comparison cards, plots) for rich messages.

Marker: ``PAPERBANANA:<profile>/cache/scratch/<name>.png ["caption"]`` on its own line.
Published via jpg.wtf (fallback: pixhost) as a direct HTTPS PNG URL and embedded inline:
``![](https://www.jpg.wtf/<id>.png "caption")``.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

_LOG = logging.getLogger(__name__)
UPLOAD_URL = "https://jpg.wtf/api/upload.php"
PIXHOST_URL = "https://api.pixhost.to/images"
MAX_BYTES = 20 * 1024 * 1024
PIXHOST_MAX_BYTES = 10 * 1024 * 1024
CACHE_TTL = 2 * 60 * 60  # Cache refresh interval
LOCK_WAIT = 5.0
HTTP_TIMEOUT = 25.0
_FAILURE = "[Иллюстрация PaperBanana недоступна]"

_MARKER_RE = re.compile(
    r"^ {0,3}PAPERBANANA:(/\S+\.(?:png|jpg|jpeg|webp))(?:[ \t]+\"([^\"\r\n]{1,200})\")?[ \t]*$",
    re.IGNORECASE)
_PNG_RE = re.compile(r"(?i)\.(?:png|jpg|jpeg|webp)[.,!?;:)]*$")
DEFAULT_CAPTION = "Иллюстрация PaperBanana"
_MIME = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
}
_URL_PATH_RE = r"/[A-Za-z0-9_-]+\.(?:png|jpg|jpeg|webp)"
# Pixhost nests the file in a numbered directory: /images/<n>/<file>.
_PIXHOST_PATH_RE = r"/images/[0-9]+/[A-Za-z0-9_-]+\.(?:png|jpg|jpeg|webp)"
_RESIDUAL_RE = re.compile(
    r"\bPAPERBANANA[ \t]*:?[ \t]*(?:\"[^\"\r\n]*(?:\"|$)|'[^'\r\n]*(?:'|$)"
    r"|(?:\r?\n[ \t]*)?/[^\s`<>\"']*|[^\s`<>\"']*)", re.IGNORECASE)


def _outside_code_lines(text: str):
    """Yield each line with whether it is ordinary text rather than code."""
    fenced: tuple[str, int] | None = None
    offset = 0
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        stripped = body.lstrip(" ")
        indent = len(body) - len(stripped)
        fence = re.match(r"(`{3,}|~{3,})", stripped) if indent < 4 else None
        closing_fence = re.fullmatch(r"(`{3,}|~{3,})[ \t]*", stripped) if indent < 4 else None
        if fenced is not None:
            yield offset, body, False
            if (closing_fence and closing_fence.group(1)[0] == fenced[0]
                    and len(closing_fence.group(1)) >= fenced[1]):
                fenced = None
        elif fence:
            fenced = (fence.group(1)[0], len(fence.group(1)))
            yield offset, body, False
        else:
            yield offset, body, indent < 4
        offset += len(line)
    if not text or text.endswith(("\n", "\r")):
        return


def _marker_matches(text: str):
    """Find syntactically eligible PAPERBANANA markers outside fenced and inline code."""
    for line_start, line, outside in _outside_code_lines(text):
        if not outside:
            continue
        m = _MARKER_RE.match(line)
        if not m:
            continue
        start = line_start + m.start()
        end = line_start + m.end()
        inline_code = text[line_start:start].count("`") % 2 == 1
        if inline_code:
            continue
        yield start, end, m.group(1), m.group(2)


def _redact(text: str) -> str:
    """Replace PAPERBANANA marker text and its attached path only."""
    matches = list(_marker_matches(text))
    if not matches:
        return text
    output = []
    cursor = 0
    for start, end, _, _ in matches:
        output.append(text[cursor:start])
        cursor = end
    output.append(text[cursor:])
    return _RESIDUAL_RE.sub("", "".join(output))


def redact_paperbanana(text: str) -> str:
    """Purely remove PAPERBANANA markers and local paths from text."""
    return _redact(text)


def _has_paperbanana_word(text: str) -> bool:
    return "PAPERBANANA" in (text or "").upper()


def _secure_read_image(path: str, profile_home: str | Path) -> bytes:
    if not os.path.isabs(path) or os.path.normpath(path) != path or not _PNG_RE.search(path):
        raise ValueError("invalid image artifact path")
    home = Path(profile_home).resolve(strict=True)
    logical_root = home / "cache" / "scratch"
    canonical_root = logical_root.resolve(strict=True)
    target = Path(path)
    if target.is_symlink():
        raise ValueError("symlink rejected")
    resolved = target.resolve(strict=True)
    if not resolved.is_relative_to(canonical_root):
        raise ValueError("artifact outside scratch")
    data = target.read_bytes()
    if len(data) > MAX_BYTES:
        raise ValueError("artifact too large")
    if data.startswith(b"\x89PNG\r\n\x1a\n") or data.startswith(b"\xff\xd8\xff") or data.startswith(b"RIFF"):
        return data
    raise ValueError("invalid image format")


def _kind(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"RIFF") and b"WEBP" in data[:16]:
        return "webp"
    return "png"


def _client_options(proxy: str | None, trust_env: bool) -> dict:
    opts: dict = {"timeout": HTTP_TIMEOUT, "trust_env": trust_env, "follow_redirects": True}
    if proxy:
        parsed = urlsplit(proxy)
        if parsed.scheme in ("http", "https"):
            opts["proxy"] = proxy
    return opts


def _validate_url(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.query or parsed.fragment:
        raise ValueError("non-https url rejected")
    if parsed.netloc.lower() not in ("www.jpg.wtf", "jpg.wtf", "img1.pixhost.to", "img2.pixhost.to", "img3.pixhost.to"):
        raise ValueError("unexpected host")
    path_re = _PIXHOST_PATH_RE if parsed.netloc.lower().endswith(".pixhost.to") else _URL_PATH_RE
    if not re.fullmatch(path_re, parsed.path):
        raise ValueError("unexpected path")
    return url


def _url_from_response(resp, *, fallback: bool = False) -> str:
    resp.raise_for_status()
    payload = resp.json()
    if not isinstance(payload, dict):
        raise ValueError("non-dict response")
    if fallback:
        url = payload.get("th_url")
        if not isinstance(url, str):
            raise ValueError("missing pixhost url")
        m = re.match(r"^https://t(\d+)\.pixhost\.to/thumbs/(\d+)/(.+)$", url)
        if not m:
            raise ValueError("unexpected pixhost thumb format")
        return _validate_url(f"https://img{m.group(1)}.pixhost.to/images/{m.group(2)}/{m.group(3)}")
    if payload.get("status") != "ok":
        raise ValueError(f"upload failed: {payload.get('status')}")
    url = payload.get("url")
    if not isinstance(url, str):
        raise ValueError("missing url field")
    return _validate_url(url)


def _upload(data: bytes, proxy: str | None, trust_env: bool) -> str:
    import httpx
    kind = _kind(data)
    # The profile proxy sometimes stalls on jpg.wtf, so retry it once without the proxy.
    routes = [(proxy, trust_env)] + ([(None, False)] if proxy else [])
    for route in routes:
        try:
            with httpx.Client(**_client_options(*route)) as client:
                primary = client.post(UPLOAD_URL, files={"file": (f"illustration.{kind}", data, _MIME.get(kind, "image/png"))})
                url = _url_from_response(primary)
            if not url.lower().endswith("." + kind):
                raise ValueError("jpg.wtf changed artifact type")
            return url
        except Exception as exc:
            primary_error = exc
    if len(data) > PIXHOST_MAX_BYTES:
        raise primary_error
    with httpx.Client(**_client_options(proxy, trust_env)) as client:
        fallback = client.post(
            PIXHOST_URL,
            files={"img": (f"illustration.{kind}", data, _MIME.get(kind, "image/png"))},
            data={"content_type": "0", "max_th_size": "150"},
            headers={"Accept": "application/json"},
        )
        return _url_from_response(fallback, fallback=True)


def _cache_dir(profile_home: Path) -> Path:
    path = profile_home / "cache" / "paperbanana_publish"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.is_dir() or path.is_symlink() or path.stat().st_uid != os.getuid():
        raise ValueError("unsafe cache")
    os.chmod(path, 0o700)
    return path


def _cached_url(cache_dir: Path, digest: str) -> str | None:
    try:
        info = (cache_dir / f"{digest}.json").lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            return None
        record = json.loads((cache_dir / f"{digest}.json").read_text(encoding="utf-8"))
        if record.get("sha256") != digest or float(record.get("expires", 0)) <= time.time():
            return None
        url = record.get("url")
        return _validate_url(url)
    except Exception:
        return None


def _publish(data: bytes, profile_home: Path, proxy: str | None, trust_env: bool) -> str:
    cache_dir = _cache_dir(profile_home)
    digest = hashlib.sha256(data).hexdigest()
    lock_file = cache_dir / f"{digest}.lock"
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        t0 = time.monotonic()
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (BlockingIOError, OSError):
                if time.monotonic() - t0 > LOCK_WAIT:
                    raise TimeoutError("cache lock wait exceeded")
                time.sleep(0.05)
        cached = _cached_url(cache_dir, digest)
        if cached:
            return cached
        url = _upload(data, proxy, trust_env)
        record = json.dumps({"sha256": digest, "url": url, "expires": time.time() + CACHE_TTL}, separators=(",", ":"))
        temp_fd, temp_name = tempfile.mkstemp(prefix=".tmp-", dir=cache_dir)
        try:
            os.fchmod(temp_fd, 0o600)
            with os.fdopen(temp_fd, "w", encoding="utf-8") as stream:
                stream.write(record)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, cache_dir / f"{digest}.json")
            dir_fd = os.open(cache_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass
        return url
    finally:
        os.close(fd)


def prepare_paperbanana(
    text: str, *, profile_home: str | Path, proxy: str | None = None, trust_env: bool = True
) -> str:
    """Publish eligible PAPERBANANA markers; redact on failure or opt-out."""
    matches = list(_marker_matches(text))
    if not matches:
        return redact_paperbanana(text) if _has_paperbanana_word(text) else text
    replacements = []
    for start, end, path, caption in matches:
        try:
            home = Path(profile_home).resolve(strict=True)
            data = _secure_read_image(path, home)
            url = _publish(data, home, proxy, trust_env)
            cap = (caption or DEFAULT_CAPTION).replace('"', "'")
            replacement = f'![]({url} "{cap}")'
        except Exception as exc:
            _LOG.warning("PaperBanana publication failed (%s)", type(exc).__name__)
            replacement = _FAILURE
        replacements.append((start, end, replacement))
    output = []
    cursor = 0
    for start, end, replacement in replacements:
        output.append(text[cursor:start])
        output.append(replacement)
        cursor = end
    output.append(text[cursor:])
    return redact_paperbanana("".join(output))
