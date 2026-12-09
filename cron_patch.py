"""``cron.delivery_handler``: a profile-configured local policy owns cron delivery targets.

Moves the local hunk of ``cron/scheduler_delivery.py::_deliver_result`` into a plugin. The hunk
runs once per target, right before ``_prepare_target_delivery``; when the handler reports the target
as handled, the target is skipped (errors are noted, never retried on another transport).

Hermes has no cron-delivery hook, so the plugin wraps ``_prepare_target_delivery`` (looked up as a
module global by ``_deliver_result``) and reads ``content``/``for_failure``/``user_cfg`` from the
calling ``_deliver_result`` frame. Unknown caller or missing locals -> the stock path, unchanged.
"""
from __future__ import annotations

import logging
import sys
from typing import Any, Callable

logger = logging.getLogger(__name__)

MARK = "_dd_rich_format"
FEATURE = "cron_delivery_handler"
STATUS: dict[str, str] = {}
_REQUIRED_LOCALS = ("content", "user_cfg", "for_failure")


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
    def _prepare_target_delivery(job, target, *args: Any, **kwargs: Any):
        caller = sys._getframe(1)
        if caller.f_code.co_name == "_deliver_result" and _profile_on():
            local = caller.f_locals
            delivery_errors = kwargs.get("delivery_errors")
            if all(k in local for k in _REQUIRED_LOCALS) and isinstance(delivery_errors, list):
                if run_handler(job, target, local["content"], local["user_cfg"], bool(local["for_failure"]),
                               delivery_errors, module._note_target_error):
                    return None  # caller: ``if t is None: continue``
            elif not STATUS.get("frame_warned"):
                STATUS["frame_warned"] = "1"
                logger.warning("dd-rich-format: _deliver_result locals changed, cron handler skipped (stock delivery)")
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
