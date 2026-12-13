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
from pathlib import Path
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

# class -> "installed" | "installed (core partial: ...)" | "core-patch" | "incompatible: ..." | "error: ..."
STATUS: dict[str, str] = {}
_WARNED: set[str] = set()
_MISSING = object()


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
            problems.append(f"{name}: signature unreadable")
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
    extra = getattr(getattr(adapter, 'config', None), 'extra', None) or {}
    if (not publish or home is None or not profile.publication_enabled(home)
            or extra.get('pr_lens_publish', True) is not True):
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


for _fn in (_prepare_pr_lens, _prepare_paperbanana):
    setattr(_fn, MARK, True)  # ours: must not be mistaken for the core's own helpers


async def _prepare_both(adapter: Any, content: str, publish: bool) -> str:
    content = await adapter._prepare_pr_lens(content, publish=publish)
    return await adapter._prepare_paperbanana(content, publish=publish)


def _signature(stock: Callable) -> Optional[inspect.Signature]:
    try:
        return inspect.signature(stock)
    except (TypeError, ValueError):
        return None


def _bind(sig: Optional[inspect.Signature], args: tuple, kwargs: dict) -> Optional[inspect.BoundArguments]:
    """Bind the call to the stock signature (``args[0]`` is ``self``). None -> let the stock method judge it."""
    if sig is None:
        return None
    try:
        bound = sig.bind(*args, **kwargs)
    except TypeError:
        return None
    bound.apply_defaults()
    return bound


def _mark(wrapper: Callable, stock: Callable, name: str, cls: type) -> Callable:
    wrapper.__wrapped__ = stock  # type: ignore[attr-defined]
    wrapper.__name__ = name
    wrapper.__qualname__ = f"{cls.__qualname__}.{name}"
    setattr(wrapper, MARK, True)
    return wrapper


# The wrappers take ``*args, **kwargs`` and bind them to the stock signature, so a parameter the core
# adds later is forwarded untouched instead of raising TypeError. A call that does not bind goes to the
# stock method as is (it raises its own error).

def _wrap_needs_rich(stock: Callable) -> Callable:
    def _needs_rich_rendering(self, *args, **kwargs):
        content = args[0] if args else kwargs.get("content")
        if isinstance(content, str) and not hasattr(self, '_tr_owner_home'):
            settings = profile.settings_of(_home(self))
            if settings is not None and settings.get('telegram', True) is True:
                if needs_rich_extra(content) or (content.strip() and settings.get('rich_all', True) is True):
                    return True
        return stock(self, *args, **kwargs)
    return _needs_rich_rendering


def _wrap_send_locked(stock: Callable) -> Callable:
    sig = _signature(stock)

    async def _send_text_locked(self, *args, **kwargs):
        if hasattr(self, '_tr_owner_home'):
            return await stock(self, *args, **kwargs)
        bound = _bind(sig, (self,) + args, kwargs)
        if bound is not None and isinstance(bound.arguments.get("content"), str) and is_active(self):
            a = bound.arguments
            try:
                refused = self._send_flood_cooldown_remaining(a.get("chat_id")) is not None
            except Exception:  # noqa: BLE001
                refused = False
            # A refused send never reaches the transport, so it must not publish; it is still redacted, which
            # keeps a cooldown that ends between this check and the stock check from leaking a marker.
            md = a.get('metadata') or {}
            publish = not refused and not (md.get('expect_edits') or md.get('_interim_send'))
            _ensure_attrs(self)
            a["content"] = await _prepare_both(self, a["content"], publish)
            return await stock(*bound.args, **bound.kwargs)
        return await stock(self, *args, **kwargs)
    return _send_text_locked


def _wrap_edit(stock: Callable) -> Callable:
    sig = _signature(stock)

    async def edit_message(self, *args, **kwargs):
        if hasattr(self, '_tr_owner_home'):
            return await stock(self, *args, **kwargs)
        bound = _bind(sig, (self,) + args, kwargs)
        if (bound is not None and isinstance(bound.arguments.get("content"), str) and is_active(self)
                and getattr(self, "_bot", None)):
            a = bound.arguments
            _ensure_attrs(self)
            # Final edits publish. Interim edits only redact; doing it for the edits the stock method skips
            # as well removes the race between our skip predicate and the stock one.
            a["content"] = await _prepare_both(self, a["content"], bool(a.get("finalize")))
            return await stock(*bound.args, **bound.kwargs)
        return await stock(self, *args, **kwargs)
    return edit_message


def _wrap_draft(stock: Callable) -> Callable:
    sig = _signature(stock)

    async def send_draft(self, *args, **kwargs):
        if hasattr(self, '_tr_owner_home'):
            return await stock(self, *args, **kwargs)
        bound = _bind(sig, (self,) + args, kwargs)
        if bound is not None and isinstance(bound.arguments.get("content"), str) and is_active(self):
            _ensure_attrs(self)
            bound.arguments["content"] = await _prepare_both(self, bound.arguments["content"], False)
            return await stock(*bound.args, **bound.kwargs)
        return await stock(self, *args, **kwargs)
    return send_draft


_WRAPPERS = {
    "_needs_rich_rendering": _wrap_needs_rich,
    "_send_text_locked": _wrap_send_locked,
    "edit_message": _wrap_edit,
    "send_draft": _wrap_draft,
}
_NEEDS_BOTH_PREPARES = ("_send_text_locked", "edit_message", "send_draft")


def _code_of(cls: type, name: str) -> Any:
    fn = cls.__dict__.get(name)
    while fn is not None and getattr(fn, MARK, False):  # our own wrapper: look at the stock body under it
        fn = getattr(fn, "__wrapped__", None)
    fn = getattr(fn, "__func__", fn)
    return getattr(fn, "__code__", None)


def core_patch_missing(cls: type) -> list[str]:
    """Which parts of the local dd core hunk are absent from *cls* (empty list == the full patch is there)."""
    missing = []
    for name in ("_prepare_pr_lens", "_prepare_paperbanana"):
        if name not in cls.__dict__ or getattr(cls.__dict__[name], MARK, False):
            missing.append(f"def {name}")
    for name in _NEEDS_BOTH_PREPARES:
        code = _code_of(cls, name)
        names = code.co_names if code is not None else ()
        for prep in ("_prepare_pr_lens", "_prepare_paperbanana"):
            if prep not in names:
                missing.append(f"{name} calls {prep}")
    code = _code_of(cls, "_needs_rich_rendering")
    if not (code is not None and any(isinstance(c, str) and "PRLENS" in c for c in code.co_consts)):
        missing.append("_needs_rich_rendering marker check")
    code = _code_of(cls, "__init__")
    if not (code is not None and "_pr_lens_home" in code.co_names):
        missing.append("__init__ sets _pr_lens_home")
    return missing


def _core_patch_signals() -> int:
    return 2 + 2 * len(_NEEDS_BOTH_PREPARES) + 2


def _warn_once(key: str, message: str, *args: Any) -> None:
    if key in _WARNED:
        logger.debug(message, *args)
        return
    _WARNED.add(key)
    logger.warning(message, *args)


def _rollback(cls: type, journal: list) -> list[str]:
    """Undo the journal newest-first; returns the names that could not be restored."""
    failed = []
    for name, prev in reversed(journal):
        try:
            if prev is _MISSING:
                if name in cls.__dict__:
                    delattr(cls, name)
            else:
                setattr(cls, name, prev)
        except Exception:  # noqa: BLE001
            failed.append(name)
    return failed


def install(cls: type) -> str:
    """Wrap *cls* (the stock TelegramAdapter) once, all or nothing. Idempotent; never raises."""
    key = f"{cls.__module__}.{cls.__qualname__}"
    journal: list = []
    try:
        if cls.__dict__.get(MARK):
            return STATUS.setdefault(key, "installed")
        missing = core_patch_missing(cls)
        if not missing:
            STATUS[key] = "core-patch"  # the whole local core hunk is still in place: do nothing
            logger.info("telegram-rich-replies: %s already carries the dd core patch, plugin idle", key)
            return STATUS[key]
        partial = len(missing) < _core_patch_signals()
        problems = check_interface(cls)
        if problems:
            STATUS[key] = "incompatible: " + "; ".join(problems)
            _warn_once(f"{key}:incompatible", "telegram-rich-replies: %s incompatible, stock adapter kept (%s)", key, STATUS[key])
            return STATUS[key]

        def put(name: str, value: Any) -> None:
            prev = cls.__dict__.get(name, _MISSING)
            setattr(cls, name, value)
            journal.append((name, prev))  # only what was really set needs undoing

        try:
            # helpers first, the class marker last: a failure anywhere leaves the journal to undo
            for name, fn in (("_prepare_pr_lens", _prepare_pr_lens), ("_prepare_paperbanana", _prepare_paperbanana)):
                if name not in cls.__dict__:
                    put(name, fn)
            if not hasattr(cls, "_RICH_CUSTOM_EMOJI_TAG_RE"):
                put("_RICH_CUSTOM_EMOJI_TAG_RE", CUSTOM_EMOJI_TAG_RE)
            for name, make in _WRAPPERS.items():
                stock = cls.__dict__.get(name) or getattr(cls, name)
                if getattr(stock, MARK, False):
                    continue  # already wrapped by an earlier install: never wrap twice
                put(name, _mark(make(stock), stock, name, cls))
            put(MARK, True)
        except Exception as exc:  # noqa: BLE001
            failed = _rollback(cls, journal)
            if failed:
                STATUS[key] = f"error: install failed ({type(exc).__name__}) and rollback failed for {', '.join(failed)}"
                logger.error("telegram-rich-replies: %s install failed (%s: %s) and could not restore %s; "
                             "the class may be partially patched", key, type(exc).__name__, exc, ", ".join(failed))
            else:
                STATUS[key] = f"incompatible: install failed ({type(exc).__name__}: {exc}), rolled back"
                _warn_once(f"{key}:install", "telegram-rich-replies: %s install failed (%s: %s); rolled back %d "
                           "attribute(s), stock adapter kept", key, type(exc).__name__, exc, len(journal))
            return STATUS[key]
        if partial:
            STATUS[key] = "installed (core partial: " + ", ".join(missing) + ")"
            _warn_once(f"{key}:partial", "telegram-rich-replies: %s carries only part of the dd core patch (missing: %s); the "
                       "plugin wrapped it on top so no PRLENS/PAPERBANANA marker can reach Telegram. "
                       "Remove the leftover core hunks.", key, ", ".join(missing))
        else:
            STATUS[key] = "installed"
        logger.info("telegram-rich-replies: rich formatting installed on %s", key)
    except Exception as exc:  # noqa: BLE001
        failed = _rollback(cls, journal)
        STATUS[key] = f"error: {type(exc).__name__}" + (f" (rollback failed for {', '.join(failed)})" if failed else "")
        logger.warning("telegram-rich-replies: install failed on %s, stock adapter kept (%s)", key, type(exc).__name__)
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
        logger.info("telegram-rich-replies: platform registry unavailable (%s)", type(exc).__name__)
        return False
    orig = PlatformRegistry.create_adapter
    if getattr(orig, MARK, False):
        return True
    if getattr(orig, '_telegram_rich_bridge', None):
        STATUS['registry'] = 'conflict: disable telegram-rich and restart the gateway'
        logger.error(STATUS['registry'])
        return False
    from . import media, rich_adapter, turn_bubble
    plugin_sha = rich_adapter.plugin_fingerprint(Path(__file__).parent)

    def create_adapter(self, name, config, *args: Any, **kwargs: Any):
        adapter = orig(self, name, config, *args, **kwargs)
        if name != 'telegram' or adapter is None or not is_active(adapter):
            return adapter
        cls = stock_class_of(adapter)
        if cls is None or type(adapter) is not cls:
            raise RuntimeError('Telegram adapter has another owner; refusing a second bridge')
        problems = rich_adapter.check_interface(cls) + check_interface(cls)
        if problems:
            raise RuntimeError('Incompatible Telegram adapter: ' + '; '.join(problems))
        home = Path(_home(adapter)).resolve(strict=True)
        digest = rich_adapter.fingerprint(sys.modules[cls.__module__])
        # Never construct a second adapter: the factory has already bound the profile.
        adapter.__class__ = rich_adapter.rich_subclass(cls, media.RichTelegramMixin, 'wrap')
        adapter._tr_owner_home = home
        if adapter._tb_enabled() and not turn_bubble.patch_turn_runner():
            raise RuntimeError('Unsupported Telegram progress runner')
        rich_adapter.write_receipt(home, mode='wrap', adapter_sha256=digest, plugin_sha256=plugin_sha,
                                   flags=media.runtime_flags(adapter))
        STATUS['registry'] = 'active'
        return adapter

    setattr(create_adapter, MARK, True)
    create_adapter.__wrapped__ = orig  # type: ignore[attr-defined]
    PlatformRegistry.create_adapter = create_adapter
    STATUS['registry'] = 'ready'
    return True
