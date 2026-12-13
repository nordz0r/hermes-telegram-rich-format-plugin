"""Safely publish explicitly requested PR Lens diagrams for rich messages.

Default Telegram format (chosen by Andrey 14.10.2026): MP4 by URL, H.264 yuv420p CRF~18, no audio,
embedded as ``![](https://www.jpg.wtf/<id>.mp4 "caption")``. A GIF marker is transcoded to MP4
(GIF-by-URL is no longer used); if the MP4 path fails, the first frame goes out as a PNG.
Marker: ``PRLENS:<profile>/cache/scratch/<name>.(mp4|gif) ["caption"]`` on its own line.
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
CACHE_TTL = 2 * 60 * 60  # Cache refresh interval, not a hosting-retention guarantee.
LOCK_WAIT = 5.0
HTTP_TIMEOUT = 20.0
_FAILURE = "[Диаграмма PR Lens недоступна]"
_MARKER_RE = re.compile(
    r"^ {0,3}PRLENS:(/[^\s`<>\"']+\.(?:gif|mp4))(?:[ \t]+\"([^\"\r\n]{1,200})\")?[ \t]*$",
    re.IGNORECASE)
_GIF_RE = re.compile(r"(?i)\.(?:gif|mp4)[.,!?;:)]*$")
DEFAULT_CAPTION = "Схема PR Lens"
_MIME = {"gif": "image/gif", "png": "image/png", "mp4": "video/mp4"}
_URL_PATH_RE = r"/[A-Za-z0-9_-]+\.(?:gif|png|mp4)"
_RESIDUAL_RE = re.compile(
    r"\bPRLENS[ \t]*:?[ \t]*(?:\"[^\"\r\n]*(?:\"|$)|'[^'\r\n]*(?:'|$)"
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
    """Find syntactically eligible markers outside fenced and inline code."""
    for offset, line, ordinary in _outside_code_lines(text):
        if not ordinary:
            continue
        for match in _MARKER_RE.finditer(line):
            yield offset + match.start(), offset + match.end(), match.group(1), match.group(2)


def _redact(text: str):
    """Replace PRLENS marker text and its attached path only."""
    output = []
    cursor = 0
    for match in _RESIDUAL_RE.finditer(text):
        end = match.end()
        while end < len(text) and not text[end].isspace() and text[end] not in "`<>\"'":
            end += 1
        output.extend((text[cursor:match.start()], _FAILURE))
        cursor = end
    output.append(text[cursor:])
    return "".join(output)


def redact_pr_lens(text: str) -> str:
    """Purely remove PRLENS markers and local paths from text."""
    return _redact(text)


def _secure_open_gif(path: str, profile_home: str | Path) -> bytes:
    if not os.path.isabs(path) or os.path.normpath(path) != path or not _GIF_RE.search(path):
        raise ValueError("invalid artifact path")
    home = Path(profile_home).resolve(strict=True)
    logical_root = home / "cache" / "scratch"
    expected_root = logical_root.resolve(strict=True)
    candidate = Path(path)
    # Require the caller's absolute spelling itself to be canonical; do not accept aliases.
    if str(candidate) != path or candidate.parent == candidate:
        raise ValueError("noncanonical artifact")
    try:
        rel = candidate.relative_to(logical_root) if candidate.is_relative_to(logical_root) else candidate.relative_to(expected_root)
    except ValueError as exc:
        raise ValueError("artifact outside scratch") from exc
    if len(rel.parts) < 1 or rel.parts[-1] in (".", ".."):
        raise ValueError("invalid artifact")

    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    dirflags = flags | getattr(os, "O_DIRECTORY", 0)
    scratch_fd = os.open(expected_root, dirflags)
    opened = []
    try:
        parent_fd = scratch_fd
        for part in rel.parts[:-1]:
            parent_fd = os.open(part, dirflags, dir_fd=parent_fd)
            opened.append(parent_fd)
        fd = os.open(rel.parts[-1], flags | os.O_NONBLOCK, dir_fd=parent_fd)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > MAX_BYTES:
                raise ValueError("invalid artifact file")
            chunks = []
            total = 0
            while True:
                chunk = os.read(fd, min(1024 * 1024, MAX_BYTES + 1 - total))
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_BYTES:
                    raise ValueError("artifact too large")
                chunks.append(chunk)
            data = b"".join(chunks)
        finally:
            os.close(fd)
    finally:
        for fd in reversed(opened):
            os.close(fd)
        os.close(scratch_fd)
    if path.lower().endswith(".mp4"):
        if data[4:8] != b"ftyp":
            raise ValueError("invalid MP4 signature")
        return data
    if not data.startswith((b"GIF87a", b"GIF89a")):
        raise ValueError("invalid GIF signature")
    import io
    from PIL import Image
    with Image.open(io.BytesIO(data)) as image:
        if image.format != "GIF":
            raise ValueError("invalid GIF image")
        image.verify()
    return data


def _url_from_response(response: httpx.Response, *, fallback: bool = False) -> str:
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("invalid upload response")
    if fallback:
        value = payload.get("th_url")
        if not isinstance(value, str):
            raise ValueError("missing thumbnail URL")
        parsed = urlsplit(value)
        match = re.fullmatch(r"t([0-9]+)\.pixhost\.to", parsed.hostname or "")
        safe_path = (parsed.path.startswith("/thumbs/")
                     and bool(re.fullmatch(r"/thumbs/[A-Za-z0-9._/-]+", parsed.path))
                     and all(part not in (".", "..") for part in parsed.path.split("/")))
        if (parsed.scheme != "https" or not match or parsed.port is not None
                or parsed.username is not None or parsed.password is not None or not safe_path
                or parsed.query or parsed.fragment
                or any(ord(char) < 32 or ord(char) == 127 for char in value)):
            raise ValueError("untrusted Pixhost URL")
        tail = parsed.path[len("/thumbs/"):]
        return f"https://img{match.group(1)}.pixhost.to/images/{tail}"
    if payload.get("status") != "ok":
        raise ValueError("image host rejected upload")
    value = payload.get("url")
    parsed = urlsplit(value) if isinstance(value, str) else None
    if (parsed is None or parsed.scheme != "https" or parsed.hostname != "www.jpg.wtf"
            or parsed.port is not None or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or not re.fullmatch(_URL_PATH_RE, parsed.path)
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("untrusted jpg.wtf URL")
    return value


def _validate_url(value) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid URL")
    parsed = urlsplit(value)
    primary = parsed.hostname == "www.jpg.wtf" and re.fullmatch(_URL_PATH_RE, parsed.path)
    pixhost = re.fullmatch(r"img[0-9]+\.pixhost\.to", parsed.hostname or "") is not None
    safe_pixhost_path = (parsed.path.startswith("/images/")
                         and bool(re.fullmatch(r"/images/[A-Za-z0-9._/-]+", parsed.path))
                         and all(part not in (".", "..") for part in parsed.path.split("/")))
    if (parsed.scheme != "https" or not (primary or (pixhost and safe_pixhost_path))
            or parsed.port is not None or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("invalid URL")
    return value


def _client_options(proxy: str | None, trust_env: bool):
    options = {"timeout": HTTP_TIMEOUT, "follow_redirects": False, "trust_env": trust_env}
    if proxy is not None:
        options["proxy"] = proxy
    return options


def _kind(data: bytes) -> str:
    if data[4:8] == b"ftyp":
        return "mp4"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    return "gif"


def _upload(data: bytes, proxy: str | None, trust_env: bool) -> str:
    import httpx
    kind = _kind(data)
    with httpx.Client(**_client_options(proxy, trust_env)) as client:
        try:
            primary = client.post(UPLOAD_URL, files={"file": (f"diagram.{kind}", data, _MIME[kind])})
            url = _url_from_response(primary)
            if not url.lower().endswith("." + kind):
                raise ValueError("jpg.wtf changed the artifact type")
            return url
        except Exception as primary_error:
            if len(data) > PIXHOST_MAX_BYTES or kind == "mp4":  # Pixhost serves images only
                raise primary_error
        fallback = client.post(
            PIXHOST_URL,
            files={"img": (f"diagram.{kind}", data, _MIME[kind])},
            data={"content_type": "0", "max_th_size": "150"},
            headers={"Accept": "application/json"},
        )
        return _url_from_response(fallback, fallback=True)


def _cache_dir(profile_home: Path) -> Path:
    path = profile_home / "cache" / "pr_lens_publish"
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
    except (OSError, ValueError, TypeError, json.JSONDecodeError, AttributeError):
        return None




def _publish(data: bytes, profile_home: Path, proxy: str | None, trust_env: bool) -> str:
    digest = hashlib.sha256(data).hexdigest()
    cache_dir = _cache_dir(profile_home)
    lock_path = cache_dir / ".lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("PR Lens cache lock timeout")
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


def _ffmpeg(args: list[str]) -> None:
    import subprocess
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", *args], check=True, timeout=180,
                   stdin=subprocess.DEVNULL, capture_output=True)


def _transcoded(path: str, kind: str) -> str:
    """Scratch sibling of a GIF/MP4: kind='mp4' -> H.264 yuv420p CRF 18 no audio; 'png' -> first frame."""
    src = Path(path)
    out = src.with_name(src.stem + (".tg.mp4" if kind == "mp4" else ".tg.png"))
    if out.exists() and out.stat().st_mtime >= src.stat().st_mtime:
        return str(out)
    if kind == "mp4":
        _ffmpeg(["-i", str(src), "-an", "-c:v", "libx264", "-crf", "18", "-preset", "slow", "-pix_fmt", "yuv420p",
                 "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-movflags", "+faststart", str(out)])
    else:
        _ffmpeg(["-i", str(src), "-frames:v", "1", str(out)])
    return str(out)


def _secure_read_png(path: str, home: Path) -> bytes:
    # The PNG is produced by us inside scratch; reuse the hardened reader's path checks via a GIF-like name.
    p = Path(path)
    if not p.resolve().is_relative_to((home / "cache" / "scratch").resolve()) or p.is_symlink():
        raise ValueError("png outside scratch")
    data = p.read_bytes()
    if not data.startswith(b"\x89PNG\r\n\x1a\n") or len(data) > MAX_BYTES:
        raise ValueError("invalid PNG")
    return data


def _publish_marker(path: str, home: Path, proxy: str | None, trust_env: bool) -> str:
    """MP4 by URL (default); fallback: PNG frame. Returns the published URL."""
    data = _secure_open_gif(path, home)  # validates scratch path + signature for .gif/.mp4
    try:
        mp4 = path if path.lower().endswith(".mp4") else _transcoded(path, "mp4")
        mp4_data = data if mp4 == path else _secure_open_gif(mp4, home)
        return _publish(mp4_data, home, proxy, trust_env)
    except Exception as exc:
        _LOG.warning("PR Lens MP4 publication failed (%s); falling back to PNG", type(exc).__name__)
    png = _transcoded(path, "png")
    return _publish(_secure_read_png(png, home), home, proxy, trust_env)


def prepare_pr_lens(
    text: str, *, profile_home: str | Path, proxy: str | None = None, trust_env: bool = True
) -> str:
    """Publish eligible PRLENS GIF markers; redact all non-published markers."""
    matches = list(_marker_matches(text))
    if not matches:
        return redact_pr_lens(text) if "PRLENS" in text.upper() else text
    replacements = []
    for start, end, path, caption in matches:
        try:
            home = Path(profile_home).resolve(strict=True)
            url = _publish_marker(path, home, proxy, trust_env)
            cap = (caption or DEFAULT_CAPTION).replace('"', "'")
            replacement = f'![]({url} "{cap}")'
        except Exception as exc:
            _LOG.warning("PR Lens publication failed (%s)", type(exc).__name__)
            replacement = _FAILURE
        replacements.append((start, end, replacement))
    output = []
    cursor = 0
    for start, end, replacement in replacements:
        output.append(text[cursor:start])
        output.append(replacement)
        cursor = end
    output.append(text[cursor:])
    return redact_pr_lens("".join(output))
