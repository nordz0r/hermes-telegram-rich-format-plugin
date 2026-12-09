"""Rich formatting for the bundled Telegram adapter, without editing the Hermes tree.

Moves these local core hunks of ``plugins/platforms/telegram/adapter.py`` into a plugin:

* ``_needs_rich_rendering``: also route PRLENS:/PAPERBANANA: markers, inline https images and
  ``<tg-emoji emoji-id=...>`` custom emoji through the rich endpoint;
* ``_prepare_pr_lens`` / ``_prepare_paperbanana``: publish (final text) or redact (previews) the
  markers before any transport sees the text;
* the calls to both in ``send`` (``_send_text_locked``), ``edit_message`` and ``send_draft``.

Hermes has no outbound-text hook for platform adapters, so the plugin wraps these methods on the
stock adapter class (the same class-level technique the telegram-rich plugin uses). Each call
re-checks the adapter's own profile opt-in; anything unexpected falls back to the stock method.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import re
import sys
from typing import Any, Callable, Optional

from . import profile

logger = logging.getLogger(__name__)

MARK = "_dd_rich_format"
FEATURE = "telegram"

MARKER_RE = re.compile(r"(?m)^\s*(?:PRLENS|PAPERBANANA):")
INLINE_IMAGE_RE = re.compile(r"!\[[^\]\n]*\]\(https://[^\s)]+(?:\s+\"[^\"\n]*\")?\)")
CUSTOM_EMOJI_TAG_RE = re.compile(r"<tg-emoji\b(?=[^>]*\bemoji-id\s*=)[^>]*>", re.IGNORECASE)
_REDACT_FALLBACK_RE = re.compile(r"(?mi)^\s*(?:PRLENS|PAPERBANANA):.*$")

# Stock methods the wrappers rely on: name -> required parameter names (async ones flagged).
REQUIRED_INTERFACE: dict[str, tuple[str, ...]] = {
    "_needs_rich_rendering": ("content",),
    "_send_text_locked": ("chat_id", "content", "reply_to", "metadata"),
    "edit_message": ("chat_id", "message_id", "content", "finalize", "metadata"),
    "send_draft": ("chat_id", "draft_id", "content", "metadata"),
    "_chat_outbound_slot_remaining": ("chat_id",),
    "_send_flood_cooldown_remaining": ("chat_id",),
}
ASYNC_METHODS = {"_send_text_locked", "edit_message", "send_draft"}

# class -> "installed" | "core-patch" | "incompatible: ..." | "error: ..."
STATUS: dict[str, str] = {}


def needs_rich_extra(content: str) -> bool:
    """The constructs the dd hunk added on top of the stock rich-rendering decision."""
    return bool(content) and bool(
        MARKER_RE.search(content) or INLINE_IMAGE_RE.search(content) or CUSTOM_EMOJI_TAG_RE.search(content))


def check_interface(cls: type) -> list[str]:
    """Problems that make wrapping unsafe on this core (empty list == compatible)."""
    problems = []
    for name, params in REQUIRED_INTERFACE.items():
        fn = inspect.getattr_static(cls, name, None)
        if fn is None:
            problems.append(f"missing {name}")
            continue
        raw = fn.__func__ if isinstance(fn, (staticmethod, classmethod)) else fn
        if name in ASYNC_METHODS and not inspect.iscoroutinefunction(raw):
            problems.append(f"{name} is not async")
        try:
            sig = inspect.signature(raw)
        except (TypeError, ValueError):
            continue
        var_kw = any(p.kind is p.VAR_KEYWORD for p in sig.parameters.values())
        problems += [f"{name}: no parameter {p}" for p in params if p not in sig.parameters and not var_kw]
    return problems


def _home(adapter: Any) -> Any:
    return getattr(adapter, "_update_receipt_dir", None)


def is_active(adapter: Any) -> bool:
    try:
        return profile.feature_on(_home(adapter), FEATURE)
    except Exception:  # noqa: BLE001
        return False


def _ensure_attrs(adapter: Any) -> None:
    """The dd hunk set these in ``__init__``; set them lazily for adapters of opted-in profiles."""
    if not hasattr(adapter, "_pr_lens_home"):
        adapter._pr_lens_home = _home(adapter)
    if not hasattr(adapter, "_pr_lens_proxy_configured"):
        extra = getattr(getattr(adapter, "config", None), "extra", None) or {}
        adapter._pr_lens_proxy_configured = extra.get("proxy_url")


def _utf16_len(text: str) -> int:
    try:
        from gateway.platforms.base import utf16_len
        return utf16_len(text)
    except Exception:  # noqa: BLE001
        return len((text or "").encode("utf-16-le")) // 2


def _redact(module_name: str, func: str, content: str) -> str:
    try:
        module = __import__(f"gateway.{module_name}", fromlist=[func])
        return getattr(module, func)(content)
    except Exception:  # noqa: BLE001
        return _REDACT_FALLBACK_RE.sub("", content)


async def _prepare(adapter: Any, content: str, *, publish: bool, word: str, module_name: str,
                   prepare_name: str, redact_name: str, label: str) -> str:
    """Body shared by the two ``_prepare_*`` methods; mirrors the dd hunk line for line."""
    if word not in (content or "").upper():
        return content
    if not hasattr(adapter, "_pr_lens_home") and is_active(adapter):
        _ensure_attrs(adapter)  # callers other than our wrappers (telegram-rich) reach here first
    home = getattr(adapter, "_pr_lens_home", None)
    if not publish or home is None:
        return _redact(module_name, redact_name, content)
    try:
        from gateway.platforms.base import gateway_trust_env, resolve_proxy_url
        module = __import__(f"gateway.{module_name}", fromlist=[prepare_name])
        prepare = getattr(module, prepare_name)
        proxy = resolve_proxy_url("TELEGRAM_PROXY", target_hosts="jpg.wtf",
                                  configured=getattr(adapter, "_pr_lens_proxy_configured", None))
        return await asyncio.to_thread(prepare, content, profile_home=home, proxy=proxy, trust_env=gateway_trust_env())
    except Exception as exc:  # noqa: BLE001
        logger.warning("[%s] %s preparation unavailable (%s)", getattr(adapter, "name", "telegram"), label,
                       type(exc).__name__)
        return _redact(module_name, redact_name, content)


async def _prepare_pr_lens(self, content: str, *, publish: bool = True) -> str:
    return await _prepare(self, content, publish=publish, word="PRLENS", module_name="pr_lens_publish",
                          prepare_name="prepare_pr_lens", redact_name="redact_pr_lens", label="PR Lens")


async def _prepare_paperbanana(self, content: str, *, publish: bool = True) -> str:
    return await _prepare(self, content, publish=publish, word="PAPERBANANA", module_name="paperbanana_publish",
                          prepare_name="prepare_paperbanana", redact_name="redact_paperbanana", label="PaperBanana")


async def _prepare_both(adapter: Any, content: str, publish: bool) -> str:
    content = await adapter._prepare_pr_lens(content, publish=publish)
    return await adapter._prepare_paperbanana(content, publish=publish)


def _wrap_needs_rich(stock: Callable) -> Callable:
    def _needs_rich_rendering(self, content: str) -> bool:
        if is_active(self) and needs_rich_extra(content):
            return True
        return stock(self, content)
    return _needs_rich_rendering


def _wrap_send_locked(stock: Callable) -> Callable:
    async def _send_text_locked(self, chat_id, content, reply_to, metadata):
        if is_active(self):
            try:
                refused = self._send_flood_cooldown_remaining(chat_id) is not None
            except Exception:  # noqa: BLE001
                refused = False
            if not refused:  # the stock body refuses before touching the text: keep that order
                _ensure_attrs(self)
                content = await _prepare_both(self, content, not (metadata or {}).get("expect_edits"))
        return await stock(self, chat_id, content, reply_to, metadata)
    return _send_text_locked


def _wrap_edit(stock: Callable) -> Callable:
    async def edit_message(self, chat_id, message_id, content, *, finalize=False, metadata=None, **kwargs):
        if is_active(self) and getattr(self, "_bot", None):
            try:
                skipped = (not finalize and _utf16_len(content) <= self.MAX_MESSAGE_LENGTH
                           and self._chat_outbound_slot_remaining(chat_id) > 0)
            except Exception:  # noqa: BLE001
                skipped = False
            if not skipped:  # a skipped interim edit never reaches the dd hunk either
                _ensure_attrs(self)
                content = await _prepare_both(self, content, finalize)
        return await stock(self, chat_id, message_id, content, finalize=finalize, metadata=metadata, **kwargs)
    return edit_message


def _wrap_draft(stock: Callable) -> Callable:
    async def send_draft(self, chat_id, draft_id, content, metadata=None):
        if is_active(self):
            _ensure_attrs(self)
            content = await _prepare_both(self, content, False)
        return await stock(self, chat_id, draft_id, content, metadata)
    return send_draft


_WRAPPERS = {
    "_needs_rich_rendering": _wrap_needs_rich,
    "_send_text_locked": _wrap_send_locked,
    "edit_message": _wrap_edit,
    "send_draft": _wrap_draft,
}


def install(cls: type) -> str:
    """Wrap *cls* (the stock TelegramAdapter) once. Idempotent; never raises."""
    key = f"{cls.__module__}.{cls.__qualname__}"
    try:
        if cls.__dict__.get(MARK):
            return STATUS.setdefault(key, "installed")
        if "_prepare_pr_lens" in cls.__dict__:
            STATUS[key] = "core-patch"  # the local core hunk is still in place: do nothing
            logger.info("dd-rich-format: %s already carries the dd core patch, plugin idle", key)
            return STATUS[key]
        problems = check_interface(cls)
        if problems:
            STATUS[key] = "incompatible: " + "; ".join(problems)
            logger.warning("dd-rich-format: %s incompatible, stock adapter kept (%s)", key, STATUS[key])
            return STATUS[key]
        for name, make in _WRAPPERS.items():
            stock = cls.__dict__.get(name) or getattr(cls, name)
            wrapper = make(stock)
            wrapper.__wrapped__ = stock  # type: ignore[attr-defined]
            wrapper.__name__ = name
            wrapper.__qualname__ = f"{cls.__qualname__}.{name}"
            setattr(cls, name, wrapper)
        cls._prepare_pr_lens = _prepare_pr_lens
        cls._prepare_paperbanana = _prepare_paperbanana
        if not hasattr(cls, "_RICH_CUSTOM_EMOJI_TAG_RE"):
            cls._RICH_CUSTOM_EMOJI_TAG_RE = CUSTOM_EMOJI_TAG_RE
        setattr(cls, MARK, True)
        STATUS[key] = "installed"
        logger.info("dd-rich-format: rich formatting installed on %s", key)
    except Exception as exc:  # noqa: BLE001
        STATUS[key] = f"error: {type(exc).__name__}"
        logger.warning("dd-rich-format: install failed on %s, stock adapter kept (%s)", key, type(exc).__name__)
    return STATUS[key]


def stock_class_of(adapter: Any) -> Optional[type]:
    """The bundled TelegramAdapter in *adapter*'s MRO (skips telegram-rich and other layers)."""
    for cls in type(adapter).__mro__:
        if cls.__name__ == "TelegramAdapter" and "_send_text_locked" in cls.__dict__:
            return cls
    return None


def _loaded_adapter_classes() -> list[type]:
    found = []
    for name, module in list(sys.modules.items()):
        if module is None or not name.endswith(".adapter") or "telegram" not in name:
            continue
        cls = getattr(module, "TelegramAdapter", None)
        if isinstance(cls, type) and "_send_text_locked" in cls.__dict__:
            found.append(cls)
    return found


def install_loaded() -> list[str]:
    return [install(cls) for cls in _loaded_adapter_classes()]


def patch_registry() -> bool:
    """Per-profile adapter modules load lazily; install on each new class at adapter creation."""
    try:
        from gateway.platform_registry import PlatformRegistry
    except Exception as exc:  # noqa: BLE001
        logger.info("dd-rich-format: platform registry unavailable (%s)", type(exc).__name__)
        return False
    orig = PlatformRegistry.create_adapter
    if getattr(orig, MARK, False):
        return True

    def create_adapter(self, name, config, *args: Any, **kwargs: Any):
        adapter = orig(self, name, config, *args, **kwargs)
        try:
            if name == "telegram" and adapter is not None:
                cls = stock_class_of(adapter)
                if cls is not None:
                    install(cls)
        except Exception as exc:  # noqa: BLE001
            logger.warning("dd-rich-format: create_adapter hook skipped (%s)", type(exc).__name__)
        return adapter

    setattr(create_adapter, MARK, True)
    create_adapter.__wrapped__ = orig  # type: ignore[attr-defined]
    PlatformRegistry.create_adapter = create_adapter
    return True
