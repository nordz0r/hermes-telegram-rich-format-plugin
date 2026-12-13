"""telegram-rich: wrap the bundled Telegram adapter instead of patching vendor code.

Why: gateway/platforms/base.py::extract_images() strips every ``![](https://...)`` from the
reply BEFORE adapter.send(), so already-hosted diagrams always leave as separate photos/
animations. Lone newlines are also turned into hard breaks, so an image line glued to a
paragraph is not a separate media block (Bot API: "Media can be specified only as a separate
block").  This plugin keeps standalone media lines inline when the reply will go out as a rich
message, separates them into their own blocks, decorates brand emoji like tg_rich_send.py, and
falls back to native attachments when rich delivery is not possible.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import re
import shutil
import stat
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Optional

from . import profile, rich_adapter, turn_bubble as _tb

logger = logging.getLogger(__name__)

_PUBLICATION_MARKER = re.compile(r"\b(?:PRLENS(?:_GRAPH)?|PAPERBANANA)[ \t]*:", re.I)
# Remove malformed/inline/fenced directives too. Never reinterpret them as MEDIA attachments.
_DIRECTIVE = re.compile(
    r"\b(?:PRLENS(?:_GRAPH)?|PAPERBANANA)[ \t]*:[ \t]*(?:\r?\n[ \t]*)?[^\r\n]*", re.I)
_SCRATCH_PATH = re.compile(r"(?:file://)?/[^\s`<>\"'()\[\]]*/cache/scratch/[^\s`<>\"'()\[\]]+")
_MARKER_REMOVED = "[Иллюстрация недоступна]"
_MEDIA_LINE_RE = re.compile(
    r"^[ ]{0,3}!\[[^\]\n]*\]\((https://[^\s)]+)(?:\s+\"[^\"\n]*\")?\)[ \t]*$")
_MEDIA_EXT_RE = re.compile(r"(?i)\.(?:gif|png|jpe?g|webp|mp4)$")
_FENCE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")



def _is_media_url(url: str) -> bool:
    return bool(_MEDIA_EXT_RE.search(url.split("?", 1)[0]))


def _iter_lines(text: str):
    """Yield (line, in_code) for each line; fenced code is never touched."""
    fence: Optional[str] = None
    for line in text.split("\n"):
        m = _FENCE_RE.match(line)
        if fence is not None:
            yield line, True
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = None
        elif m:
            fence = m.group(1)
            yield line, True
        else:
            yield line, False


def standalone_media_urls(text: str) -> list[str]:
    if not text or "![" not in text:
        return []
    return [m.group(1) for line, code in _iter_lines(text) if not code
            for m in [_MEDIA_LINE_RE.match(line)] if m and _is_media_url(m.group(1))]


def separate_media_blocks(text: str) -> str:
    """Put a blank line before/after every standalone media line (outside code)."""
    if not text or "![" not in text:
        return text
    out: list[str] = []
    lines = list(_iter_lines(text))
    for idx, (line, code) in enumerate(lines):
        m = None if code else _MEDIA_LINE_RE.match(line)
        if m and _is_media_url(m.group(1)):
            if out and out[-1].strip():
                out.append("")
            out.append(line.strip())
            nxt = lines[idx + 1][0] if idx + 1 < len(lines) else ""
            if nxt.strip():
                out.append("")
        else:
            out.append(line)
    return "\n".join(out)


def strip_standalone_media(text: str) -> str:
    keep = [line for line, code in _iter_lines(text)
            if code or not ((m := _MEDIA_LINE_RE.match(line)) and _is_media_url(m.group(1)))]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(keep)).strip()


# Per-send() collector: media URLs whose rich send was rejected (legacy MarkdownV2 path took over).
_LEGACY_MEDIA: contextvars.ContextVar[Optional[list]] = contextvars.ContextVar("telegram_rich_legacy_media", default=None)
_RICH_DRAFT = contextvars.ContextVar("telegram_rich_header_draft", default=None)
_PUBLICATION_HOME = contextvars.ContextVar("telegram_rich_publication_home", default=None)
# A bounded path index for a repeated marker after its scratch source has been cleaned up.
# Existing files always go through the publisher's content-hash cache instead.
_PUBLISHED_PATHS = OrderedDict()
_PUBLISHED_LOCK = threading.Lock()


_PLACEHOLDER_TASKS: set = set()  # strong refs to background PR Lens renders



def _publication_candidate(text):
    # No regex, imports, file access or worker dispatch for normal text.
    return bool(text and ":" in text and _PUBLICATION_MARKER.search(text))


def _redact_publication(text):
    if _publication_candidate(text):
        text = _DIRECTIVE.sub(_MARKER_REMOVED, text)
    if text and "/cache/scratch/" in text:
        text = _SCRATCH_PATH.sub("[локальный файл]", text)
    return text


def _artifact_path(path, home):
    """Reject noncanonical names and symlinks, including scratch and parent directories."""
    artifact = Path(path)
    scratch = home / "cache" / "scratch"
    if str(artifact) != path or ".." in artifact.parts or not artifact.is_relative_to(scratch):
        raise ValueError("artifact outside profile scratch")
    current = home
    for part in artifact.relative_to(home).parts:
        current /= part
        if current.is_symlink():
            raise ValueError("artifact symlink")
    return artifact


def _publish_markers(text, publisher, prepare, home, proxy):
    keep, cursor = [], 0
    for start, end, path, caption in publisher._marker_matches(text):
        replacement = _MARKER_REMOVED
        try:
            artifact = _artifact_path(path, home)
            key = home, path
            try:
                info = artifact.stat(follow_symlinks=False)
            except FileNotFoundError:
                with _PUBLISHED_LOCK:
                    record = _PUBLISHED_PATHS.get(key)
                    if record and record[0] > time.monotonic():
                        _PUBLISHED_PATHS.move_to_end(key)
                        replacement = f'![]({record[1]} "{caption or publisher.DEFAULT_CAPTION}")'
            else:
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_nlink != 1 or info.st_size > publisher.MAX_BYTES):
                    raise ValueError("unsafe publication artifact")
                replacement = prepare(text[start:end], profile_home=home, proxy=proxy, trust_env=False)
                if match := _MEDIA_LINE_RE.fullmatch(replacement):
                    with _PUBLISHED_LOCK:
                        _PUBLISHED_PATHS[key] = (time.monotonic() + publisher.CACHE_TTL, match[1])
                        _PUBLISHED_PATHS.move_to_end(key)
                        if len(_PUBLISHED_PATHS) > 256:
                            _PUBLISHED_PATHS.popitem(last=False)
        except (OSError, ValueError):
            pass
        keep.extend((text[cursor:start], replacement))
        cursor = end
    if not keep:
        return text
    keep.append(text[cursor:])
    return "".join(keep)


def _publication_allowed(profile_home, owner_home):
    if not profile.publication_enabled(profile_home):
        return False
    if owner_home in (None, profile_home):
        return True
    # Shared transport: read the effective routed profile, not the bot owner's config alone.
    from gateway.config import Platform, load_gateway_config
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    token = set_hermes_home_override(profile_home)
    try:
        config = load_gateway_config(strict=True).platforms.get(Platform.TELEGRAM)
        return config is not None and config.extra.get("pr_lens_publish", True) is True
    finally:
        reset_hermes_home_override(token)


def _prepare_publication(text, *, profile_home, owner_home, extra):
    """Reuse the overlay publishers also called by cron; never consult the upstream adapter."""
    profile_home = profile_home.resolve(strict=True)
    if not _publication_candidate(text) or not _publication_allowed(profile_home, owner_home):
        return _redact_publication(text)
    proxy = extra.get("publication_proxy_url") if owner_home in (None, profile_home) else None
    if not proxy and owner_home in (None, profile_home):
        proxy = extra.get('proxy_url')
    if "PRLENS" in text.upper():
        from gateway import pr_lens_publish as publisher
        text = _publish_markers(text, publisher, publisher.prepare_pr_lens, profile_home, proxy)
    if "PAPERBANANA" in text.upper():
        from gateway import paperbanana_publish as publisher
        text = _publish_markers(text, publisher, publisher.prepare_paperbanana, profile_home, proxy)
    return _redact_publication(text)


def tidy_rich_markdown(md: str) -> str:
    """Keep blank lines truly blank so media, lists and HTML blocks stay separate."""
    if not md or ("\n" not in md and "\r" not in md):
        return md
    md = md.replace("\r\n", "\n").replace("\r", "\n")
    md = re.sub(r"(?m)^[ \t]+$", "", md)
    md = re.sub(r"[ \t]+\n(?=\n)", "\n", md)
    return re.sub(r"(?m)^(\s*</?(?:details|summary)\b[^\n]*?)[ \t]+$", r"\1", md)


def _shield_directives(extract, content, *, redact_paths=False):
    if not _publication_candidate(content):
        return extract(_redact_publication(content) if redact_paths else content)
    # Do not let the stock MEDIA or bare-path extractors turn a directive into a private file upload.
    # Restore the directive only for the later final publisher, not in the extracted attachments.
    saved = {}

    def shield(match):
        key = f"\x00TRPUB{len(saved)}\x00"
        saved[key] = match[0]
        return key
    masked = _DIRECTIVE.sub(shield, content)
    attachments, cleaned = extract(_redact_publication(masked) if redact_paths else masked)
    for key, directive in saved.items():
        cleaned = cleaned.replace(key, directive)
    return attachments, cleaned


class _RichMediaMixin:
    """Mixed in front of the bundled TelegramAdapter class (MRO), never edits its source."""

    def _rich_message_payload(self, content, *args: Any, **kwargs: Any):
        payload = super()._rich_message_payload(content, *args, **kwargs)
        payload["markdown"] = tidy_rich_markdown(payload["markdown"])
        return payload

    def extract_media(self, content):
        return _shield_directives(super().extract_media, content)

    def extract_local_files(self, content):
        return _shield_directives(super().extract_local_files, content, redact_paths=True)

    def extract_images(self, content: str):
        return _shield_directives(self._tr_extract_images, content)

    def _tr_extract_images(self, content: str):
        base = super().extract_images  # staticmethod on BasePlatformAdapter
        try:
            if not standalone_media_urls(content) or not self._rich_transport_available():
                return base(content)
            # Keep standalone media lines inline (rich media blocks); extract only the rest.
            placeholder = {}
            kept = []
            for line, code in _iter_lines(content):
                m = None if code else _MEDIA_LINE_RE.match(line)
                if m and _is_media_url(m.group(1)):
                    key = f"\x00TRMEDIA{len(placeholder)}\x00"
                    placeholder[key] = line
                    kept.append(key)
                else:
                    kept.append(line)
            images, cleaned = base("\n".join(kept))
            for key, line in placeholder.items():
                cleaned = cleaned.replace(key, line)
            return images, cleaned
        except Exception as exc:
            logger.warning("telegram-rich: extract_images fallback (%s)", type(exc).__name__)
            return base(content)

    def _needs_rich_rendering(self, content: str) -> bool:
        """tg_rich_send semantics: every non-empty reply is a rich message (opt-out: extra.rich_all=false)."""
        from .telegram_patch import needs_rich_extra
        options = self._tr_extra()
        if options and content and (needs_rich_extra(content) or (options.get('rich_all') is True and content.strip())):
            return True
        return super()._needs_rich_rendering(content)

    def _tr_pr_lens_allowed(self) -> bool:
        """extra.pr_lens_publish=false (psychology): never upload PRLENS files to public hosts."""
        return self._tr_extra().get('pr_lens_publish', False) is True

    def _tr_extra(self):
        extra = getattr(getattr(self, 'config', None), 'extra', None) or {}
        owner = getattr(self, '_tr_owner_home', None)
        if owner is None:
            return extra
        settings = profile.settings_of(owner)
        if settings is None or settings.get('telegram', True) is not True:
            return {}
        merged = {**extra, **settings}
        merged.setdefault('rich_all', True)
        merged['pr_lens_publish'] = (settings.get('publish_media') is True
                                     and extra.get('pr_lens_publish', True) is True)
        return merged

    _tr_redact = staticmethod(_redact_publication)
    _tr_uncertain = staticmethod(rich_adapter.delivery_uncertain)
    _tr_unknown_result = staticmethod(rich_adapter.uncertain_result)

    async def _prepare_pr_lens(self, content: str, *, publish: bool = True) -> str:
        if (not publish or not _publication_candidate(content) or not self._tr_pr_lens_allowed()):
            return _redact_publication(content)
        try:
            return await asyncio.to_thread(_prepare_publication, content, profile_home=self._tr_profile_home(),
                                           owner_home=getattr(self, "_tr_owner_home", None), extra=self._tr_extra())
        except Exception as exc:
            # Preparation failed before Telegram delivery. The original directive never goes to stock.
            logger.warning("telegram-rich: publication preparation failed (%s)", type(exc).__name__)
            return _redact_publication(content)

    def _tr_guard_result(self, result):
        if result is not None and not result.success and result.retryable:
            raw = result.raw_response
            if not (isinstance(raw, dict) and raw.get("never_sent") is True):
                return self._tr_unknown_result()
        return result

    async def _try_send_rich(self, chat_id, content, reply_to, metadata):
        return self._tr_guard_result(await super()._try_send_rich(chat_id, content, reply_to, metadata))

    async def _try_edit_rich(self, chat_id, message_id, content, metadata=None):
        return self._tr_guard_result(await super()._try_edit_rich(chat_id, message_id, content, metadata))

    def format_message(self, content: str, *args: Any, **kwargs: Any):
        pending = _LEGACY_MEDIA.get()
        if pending is not None and (urls := standalone_media_urls(content)):
            pending.extend(urls)  # stock selected legacy; keep images separate from MarkdownV2 text
            content = strip_standalone_media(content)
        return super().format_message(content, *args, **kwargs)

    def _tr_profile_home(self):
        from hermes_constants import get_hermes_home
        return Path(_PUBLICATION_HOME.get() or getattr(self, '_tr_owner_home', None) or get_hermes_home())

    async def send_final_ledgered(self, event, session_key, text_content, metadata, *, reply_to,
                                  is_ephemeral_response=False):
        if not _publication_candidate(text_content):
            return await super().send_final_ledgered(event, session_key, text_content, metadata, reply_to=reply_to,
                                                     is_ephemeral_response=is_ephemeral_response)
        # v1 binds the routed home for extraction but records the ledger in the transport's home.
        # Capture the routed home for publication without moving any stock ledger I/O to that home.
        with self._media_delivery_scope(event.source):
            from hermes_constants import get_hermes_home
            home = Path(get_hermes_home())
        token = _PUBLICATION_HOME.set(home)
        try:
            return await super().send_final_ledgered(event, session_key, text_content, metadata, reply_to=reply_to,
                                                     is_ephemeral_response=is_ephemeral_response)
        finally:
            _PUBLICATION_HOME.reset(token)

    def _tr_graph_markers(self, content):
        if (not content or not self._tr_pr_lens_allowed() or not self._tr_extra().get("prlens_placeholder")
                or "PRLENS_GRAPH:" not in content.upper()):
            return None
        try:
            from gateway import prlens_placeholder as pp
            # The legacy helper also accepts inline markers. Gateway publication requires a full,
            # non-code directive line and never renders anything from another profile's scratch.
            offset = 0
            markers = []
            for line, code in _iter_lines(content):
                if not code and (m := pp.GRAPH_RE.fullmatch(line.strip(" \r"))) and not line.startswith("    "):
                    markers.append(pp.GraphMarker(offset, offset + len(line), m[1], m[2] or "Схема"))
                offset += len(line) + 1
            return (pp, markers) if markers else None
        except (ImportError, AttributeError):
            return None

    async def _tr_graph(self, content):
        graph = self._tr_graph_markers(content)
        if graph is None:
            return None
        pp, markers = graph

        def checked(home):
            home = home.resolve(strict=True)
            if not _publication_allowed(home, getattr(self, "_tr_owner_home", None)):
                return None
            valid = []
            for marker in markers:
                try:
                    pp.safe_graph_path(str(_artifact_path(marker.path, home)), home)
                except (OSError, ValueError):
                    continue
                valid.append(marker)
            return (pp, valid, home) if valid else None

        try:
            return await asyncio.to_thread(checked, self._tr_profile_home())
        except Exception as exc:
            logger.warning("telegram-rich: graph policy check failed (%s)", type(exc).__name__)
            return None

    def _tr_render_graphs(self, pp, markers, *, home, content):
        scratch = _artifact_path(str(home / "cache" / "scratch" / ".check"), home).parent
        build = home / "skills" / "pr-lens-diagrams" / "scripts" / "pr-lens-build.sh"
        with tempfile.TemporaryDirectory(prefix=".rich-graph-", dir=scratch) as work:
            results = {}
            for marker in markers:
                if marker.path in results:
                    continue
                try:
                    graph = pp.safe_graph_path(str(_artifact_path(marker.path, home)), home)
                    staged = Path(work) / f"{len(results)}.graph.json"
                    shutil.copyfile(graph, staged)
                    render = pp.make_build_renderer(build, timeout=float(self._tr_extra().get("prlens_render_timeout", 180)))
                    results[marker.path] = asyncio.run(render(staged))
                except Exception as exc:
                    results[marker.path] = None
                    logger.warning("telegram-rich: graph render failed (%s)", type(exc).__name__)
            final = pp._replace(content, markers, lambda mk: (
                f'PRLENS:{results[mk.path]} "{mk.caption}"' if results.get(mk.path) else ""))
            return _prepare_publication(final or _MARKER_REMOVED, profile_home=home,
                                        owner_home=getattr(self, "_tr_owner_home", None), extra=self._tr_extra())

    def _tr_placeholder_spawn(self, graph, chat_id, message_id, content, metadata):
        pp, markers, home = graph

        async def run():
            try:
                final = await asyncio.to_thread(self._tr_render_graphs, pp, markers, home=home, content=content)
            except Exception as exc:
                logger.warning("telegram-rich: graph preparation failed (%s)", type(exc).__name__)
                final = _redact_publication(content)
            try:
                await self._tr_edit(chat_id, message_id, final, finalize=True, metadata=metadata, publish=False)
            except Exception as exc:
                logger.warning("telegram-rich: graph edit outcome unknown (%s)", type(exc).__name__)

        task = asyncio.create_task(run())
        _PLACEHOLDER_TASKS.add(task)
        task.add_done_callback(_PLACEHOLDER_TASKS.discard)

    async def send(self, chat_id: str, content: str, reply_to: Optional[str] = None,
                   metadata: Optional[dict[str, Any]] = None, **kwargs: Any):
        md = metadata or {}
        preview = md.get("expect_edits") or md.get("_interim_send")
        if _publication_candidate(content) and self._send_flood_cooldown_remaining(chat_id) is not None:
            preview = True
        if not preview and _publication_candidate(content):
            preview = bool(_tb.caller_kind() or _tb.consumer_finalize_kind() == "preamble")
        if not preview and (graph := await self._tr_graph(content)):
            pp, markers, _home = graph
            first = await self._tr_send(chat_id, _redact_publication(pp._replace(content, markers, lambda _: pp.PLACEHOLDER)),
                                        reply_to, metadata, publish=False, **kwargs)
            if first.success and first.message_id is not None:
                self._tr_placeholder_spawn(graph, chat_id, first.message_id, content, metadata)
            return first
        return await self._tr_send(chat_id, content, reply_to, metadata, publish=not preview, **kwargs)

    async def _tr_send(self, chat_id, content, reply_to, metadata, *, publish, **kwargs):
        content = separate_media_blocks(_redact_publication(await self._prepare_pr_lens(content, publish=publish)))
        urls = standalone_media_urls(content)
        if not urls or not publish:
            return await super().send(chat_id, content, reply_to=reply_to, metadata=metadata, **kwargs)
        pending = []
        token = _LEGACY_MEDIA.set(pending)
        try:
            if not self._should_attempt_rich(content, metadata=metadata) and not strip_standalone_media(content):
                pending.extend(urls)
                result = await super().send(chat_id, "", reply_to=reply_to, metadata=metadata, **kwargs)
            else:
                result = await super().send(chat_id, content, reply_to=reply_to, metadata=metadata, **kwargs)
        finally:
            _LEGACY_MEDIA.reset(token)
        if not result.success:
            return result  # no attachment sends after ambiguous or failed text delivery
        for url in dict.fromkeys(pending):
            send_media = self.send_animation if url.lower().split("?", 1)[0].endswith((".gif", ".mp4")) else self.send_image
            media = await send_media(chat_id, url, reply_to=reply_to, metadata=metadata)
            if not media.success:
                # Text or an earlier attachment may already be visible. Never retry the whole message.
                return self._tr_unknown_result() if result.message_id is not None else media
            if result.message_id is None:
                result = media
        return result

    async def _tr_edit(self, chat_id, message_id, content, *, finalize, metadata, publish=True, **kwargs):
        current = await self._prepare_pr_lens(content, publish=publish and finalize)
        current = separate_media_blocks(_redact_publication(current))
        return await super().edit_message(chat_id, message_id, current, finalize=finalize, metadata=metadata, **kwargs)

    async def edit_message(self, chat_id, message_id, content, *, finalize=False, metadata=None, **kwargs):
        preview = _publication_candidate(content) and bool(_tb.caller_kind() or _tb.consumer_finalize_kind() == "preamble")
        if finalize and not preview and (graph := await self._tr_graph(content)):
            pp, markers, _home = graph
            first = await self._tr_edit(chat_id, message_id, pp._replace(content, markers, lambda _: pp.PLACEHOLDER),
                                        finalize=True, metadata=metadata, publish=False, **kwargs)
            if first.success:
                self._tr_placeholder_spawn(graph, chat_id, first.message_id or message_id, content, metadata)
            return first
        return await self._tr_edit(chat_id, message_id, content, finalize=finalize, metadata=metadata,
                                   publish=not preview, **kwargs)

    async def send_draft(self, chat_id, draft_id, content, metadata=None, *args, **kwargs):
        return await super().send_draft(chat_id, draft_id, _redact_publication(content), metadata, *args, **kwargs)

    async def _tr_header_draft(self, chat_id, draft_id, plain, rich, metadata):
        token = _RICH_DRAFT.set(_redact_publication(rich))
        try:
            return await super().send_draft(chat_id, draft_id, _redact_publication(plain), metadata)
        finally:
            _RICH_DRAFT.reset(token)

    async def _try_send_rich_draft(self, chat_id, draft_id, content, metadata):
        return await super()._try_send_rich_draft(chat_id, draft_id, _RICH_DRAFT.get() or content, metadata)




class RichTelegramMixin(_tb.TurnBubbleMixin, _RichMediaMixin):
    """Turn bubble (extra.turn_bubble, default off) in front of the rich/media layer."""


def runtime_flags(adapter):
    rich_messages = bool(adapter._rich_messages_enabled)
    rich_drafts = bool(rich_messages and adapter._rich_drafts_enabled)
    extra = adapter._tr_extra()
    return {
        "rich_messages": rich_messages,
        "rich_drafts": rich_drafts,
        "rich_all": extra.get("rich_all", True) is True,
        "turn_bubble": adapter._tb_enabled(),
        "turn_header": adapter._tb_header(),
        "pr_lens_publish": adapter._tr_pr_lens_allowed(),
        "prlens_placeholder": bool(adapter._tr_pr_lens_allowed() and extra.get("prlens_placeholder")),
    }


