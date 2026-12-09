"""``cron.delivery_handler``: a profile-configured local policy owns cron delivery targets.

Moves the local hunk of ``cron/scheduler_delivery.py::_deliver_result`` into a plugin. The hunk
runs once per target, right before ``_prepare_target_delivery``; when the handler reports the target
as handled, the target is skipped (errors are noted, never retried on another transport).

Hermes has no cron-delivery hook, so the plugin wraps ``_prepare_target_delivery`` (looked up as a
module global by ``_deliver_result``) and reads ``content``/``for_failure``/``user_cfg`` from the
calling ``_deliver_result`` frame. Unknown caller or missing locals -> the stock path, unchanged.
"""
from __future__ import annotations

import inspect
import logging
import sys
from typing import Any, Callable

logger = logging.getLogger(__name__)

MARK = "_dd_rich_format"
FEATURE = "cron_delivery_handler"
STATUS: dict[str, str] = {}
_WARNED: set[str] = set()
_REQUIRED_LOCALS = ("content", "user_cfg", "for_failure")


def _warn_once(key: str, message: str, *args: Any) -> None:
    if key in _WARNED:
        return
    _WARNED.add(key)
    logger.warning(message, *args)


def _code(fn: Callable) -> Any:
    try:
        return getattr(inspect.unwrap(fn), "__code__", None)
    except ValueError:
        return getattr(fn, "__code__", None)


def calls_prepare(deliver_result: Callable) -> bool:
    """``_deliver_result`` still names ``_prepare_target_delivery`` (the call the plugin hooks)."""
    code = _code(deliver_result)
    return bool(code and "_prepare_target_delivery" in code.co_names)


def core_has_handler(deliver_result: Callable) -> bool:
    """True when ``_deliver_result`` still carries the local core hunk (never run the handler twice)."""
    code = getattr(deliver_result, "__code__", None)
    return bool(code and "delivery_handler" in code.co_consts)


def run_handler(job: dict, target: dict, content: Any, user_cfg: Any, for_failure: bool,
                delivery_errors: list, note_error: Callable) -> bool:
    """The dd hunk, verbatim in behaviour. Returns True when the target was handled."""
    handler_path = (user_cfg or {}).get("cron", {}).get("delivery_handler")
    if not handler_path:
        return False
    try:
        import runpy
        from hermes_constants import get_hermes_home
        handler = runpy.run_path(handler_path)["deliver"]
        handled, handler_error = handler(job, target, content, get_hermes_home(), for_failure=for_failure)
    except Exception as exc:  # noqa: BLE001
        handled, handler_error = True, f"cron delivery handler failed ({type(exc).__name__})"
    if handled:
        if handler_error:
            note_error(job, handler_error, delivery_errors)
        return True
    return False


def _profile_on() -> bool:
    """The job's profile (cron runs inside its home scope) must enable the plugin and the feature."""
    try:
        from hermes_constants import get_hermes_home
        from . import profile
        return profile.feature_on(get_hermes_home(), FEATURE)
    except Exception:  # noqa: BLE001
        return False


def make_wrapper(module: Any, stock: Callable) -> Callable:
    deliver_code = _code(module._deliver_result)

    def _prepare_target_delivery(job, target, *args: Any, **kwargs: Any):
        caller = sys._getframe(1)
        known = caller.f_code.co_name == "_deliver_result" or caller.f_code is deliver_code
        if not known and _profile_on():
            where = f"{caller.f_code.co_name} ({caller.f_code.co_filename}:{caller.f_lineno})"
            _warn_once(f"caller:{caller.f_code.co_name}",
                       "dd-rich-format: _prepare_target_delivery called from %s, not from _deliver_result; the cron "
                       "delivery handler is NOT run for this call (stock delivery). Update the plugin.", where)
        if known and _profile_on():
            local = caller.f_locals
            delivery_errors = kwargs.get("delivery_errors")
            if all(k in local for k in _REQUIRED_LOCALS) and isinstance(delivery_errors, list):
                if run_handler(job, target, local["content"], local["user_cfg"], bool(local["for_failure"]),
                               delivery_errors, module._note_target_error):
                    return None  # caller: ``if t is None: continue``
            else:
                _warn_once("locals", "dd-rich-format: _deliver_result locals changed, cron handler skipped "
                                     "(stock delivery)")
        return stock(job, target, *args, **kwargs)
    return _prepare_target_delivery


def install() -> str:
    """Wrap ``cron.scheduler_delivery._prepare_target_delivery`` once per process. Never raises."""
    try:
        from cron import scheduler_delivery as module
    except Exception as exc:  # noqa: BLE001
        STATUS["cron"] = f"unavailable: {type(exc).__name__}"
        return STATUS["cron"]
    try:
        stock = getattr(module, "_prepare_target_delivery", None)
        if stock is None or not hasattr(module, "_deliver_result") or not hasattr(module, "_note_target_error"):
            STATUS["cron"] = "incompatible: cron.scheduler_delivery shape changed"
            logger.warning("dd-rich-format: %s, cron handler off", STATUS["cron"])
            return STATUS["cron"]
        if getattr(stock, MARK, False):
            return STATUS.setdefault("cron", "installed")
        if core_has_handler(module._deliver_result):
            STATUS["cron"] = "core-patch"
            logger.info("dd-rich-format: core still has cron.delivery_handler, plugin idle for cron")
            return STATUS["cron"]
        if not calls_prepare(module._deliver_result):
            STATUS["cron"] = "incompatible: _deliver_result no longer calls _prepare_target_delivery"
            logger.warning("dd-rich-format: %s, cron handler off (stock delivery)", STATUS["cron"])
            return STATUS["cron"]
        wrapper = make_wrapper(module, stock)
        setattr(wrapper, MARK, True)
        wrapper.__wrapped__ = stock  # type: ignore[attr-defined]
        module._prepare_target_delivery = wrapper
        STATUS["cron"] = "installed"
        logger.info("dd-rich-format: cron.delivery_handler installed")
    except Exception as exc:  # noqa: BLE001
        STATUS["cron"] = f"error: {type(exc).__name__}"
        logger.warning("dd-rich-format: cron install failed (%s)", type(exc).__name__)
    return STATUS["cron"]
