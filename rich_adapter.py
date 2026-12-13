"""Adapter compatibility, checked mode selection and per-start Telegram receipts."""
from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
import secrets
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

RECEIPT_NAME = 'telegram-rich-replies.json'
BRIDGE = 'telegram-rich-replies/registry-v1'

# Actual calls made across the mixin boundary, including keyword-only arguments.
# A binding probe detects positional-only drift and new required arguments too.
_ARG = object()
_INTERFACE = {
    "send": (True, 2, ("reply_to", "metadata")),
    "edit_message": (True, 3, ("finalize", "metadata")),
    "send_animation": (True, 2, ("reply_to", "metadata")),
    "send_image": (True, 2, ("reply_to", "metadata")),
    "delete_message": (True, 2, ()),
    "extract_images": (False, 1, ()),
    "extract_media": (False, 1, ()),
    "extract_local_files": (False, 1, ()),
    "send_final_ledgered": (True, 4, ("reply_to", "is_ephemeral_response")),
    "_media_delivery_scope": (False, 1, ()),
    "format_message": (False, 1, ()),
    "_try_send_rich": (True, 4, ()),
    "_try_edit_rich": (True, 4, ()),
    "_try_send_rich_draft": (True, 4, ()),
    "prefers_fresh_final_streaming": (False, 1, ("metadata",)),
    "_rich_message_payload": (False, 1, ("skip_entity_detection",)),
    "_needs_rich_rendering": (False, 1, ()),
    "_should_attempt_rich": (False, 1, ("metadata",)),
    "_rich_transport_available": (False, 0, ()),
    "_rich_content_ok": (False, 1, ()),
    "send_draft": (True, 4, ()),
    "supports_draft_streaming": (False, 2, ()),
    "connect": (True, 0, ()),
}




def fingerprint(module_or_path) -> str:
    return hashlib.sha256(Path(getattr(module_or_path, "__file__", module_or_path)).read_bytes()).hexdigest()


def plugin_fingerprint(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted([root / 'plugin.yaml', *root.glob('*.py'), *root.glob('overlay/*.py')]):
        digest.update(path.relative_to(root).as_posix().encode() + b'\0' + bytes.fromhex(fingerprint(path)))
    return digest.hexdigest()


def check_interface(stock_cls: type) -> list[str]:
    problems = []
    for name, (is_async, argc, keywords) in _INTERFACE.items():
        fn = inspect.getattr_static(stock_cls, name, None)
        if fn is None:
            problems.append(f"missing {name}")
            continue
        if isinstance(fn, staticmethod):
            fn = fn.__func__
        elif isinstance(fn, classmethod):
            fn = getattr(stock_cls, name)
        else:
            argc += 1  # self
        if inspect.iscoroutinefunction(fn) != is_async:
            problems.append(f"{name}: expected {'async' if is_async else 'sync'}")
        try:
            inspect.signature(fn).bind(*([_ARG] * argc), **dict.fromkeys(keywords, _ARG))
        except (TypeError, ValueError):
            problems.append(f"{name}: incompatible call signature")
    return problems


def write_private_json(path: Path, data: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent = path.parent.stat()
    if path.parent.is_symlink() or parent.st_uid != os.getuid() or parent.st_mode & 0o022:
        raise ValueError("unsafe Telegram Rich state directory")
    fd, temp = tempfile.mkstemp(prefix=".telegram-rich-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
        fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        Path(temp).unlink(missing_ok=True)


_nonce_by_pid: tuple[int, str] | None = None


def write_receipt(home: Path, *, mode: str, adapter_sha256: str, plugin_sha256: str, flags: dict) -> None:
    global _nonce_by_pid
    pid = os.getpid()
    if _nonce_by_pid is None or _nonce_by_pid[0] != pid:
        _nonce_by_pid = pid, os.environ.get("INVOCATION_ID") or secrets.token_hex(16)
    start = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    write_private_json(home / "state" / RECEIPT_NAME, {
        "schema": 1, "bridge": BRIDGE, "profile_home": str(home), "pid": pid,
        "boot_id": boot_id, "process_start_ticks": int(start), "nonce": _nonce_by_pid[1],
        "mode": mode, "adapter_sha256": adapter_sha256, "plugin_sha256": plugin_sha256,
        "flags": flags,
    })


def uncertain_result():
    from gateway.platforms.base import SendResult
    return SendResult(success=False, retryable=False, error="delivery_uncertain",
                      raw_response={"delivery_uncertain": True})


def delivery_uncertain(result) -> bool:
    raw = getattr(result, "raw_response", None)
    return isinstance(raw, dict) and raw.get("delivery_uncertain") is True


class SafeRichMixin:
    """Never retry a send/edit after entering the delivery chain on an unknown exception."""

    async def send(self, chat_id, content, reply_to=None, metadata=None, **kwargs):
        try:
            return await super().send(chat_id, content, reply_to=reply_to, metadata=metadata, **kwargs)
        except Exception as exc:
            logger.warning("telegram-rich: send outcome unknown (%s)", type(exc).__name__)
            return uncertain_result()

    async def edit_message(self, chat_id, message_id, content, *, finalize=False, metadata=None, **kwargs):
        try:
            return await super().edit_message(chat_id, message_id, content, finalize=finalize,
                                              metadata=metadata, **kwargs)
        except Exception as exc:
            logger.warning("telegram-rich: edit outcome unknown (%s)", type(exc).__name__)
            return uncertain_result()


_CLASS_CACHE: dict[tuple[type, type, str], type] = {}


def rich_subclass(stock_cls: type, mixin: type, mode: str = "subclass") -> type:
    key = stock_cls, mixin, mode
    if key not in _CLASS_CACHE:
        name = "RichTelegramAdapter" if mode == "subclass" else f"Rich{stock_cls.__name__}"
        _CLASS_CACHE[key] = type(name, (SafeRichMixin, mixin, stock_cls), {
            "__module__": __name__, "_tr_stock_cls": stock_cls, "_tr_adapter_mode": mode,
        })
    return _CLASS_CACHE[key]
