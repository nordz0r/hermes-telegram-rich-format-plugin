"""``cron.delivery_handler``: a profile-configured local policy owns cron delivery targets.

Moves the local hunk of ``cron/scheduler_delivery.py::_deliver_result`` into a plugin. The hunk
runs once per target, right before ``_prepare_target_delivery``; when the handler reports the target
as handled, the target is skipped (errors are noted, never retried on another transport).

Bind one delivery context per call, before Hermes enters its own target loop. Nested jobs
restore the outer context and unrelated callers keep stock delivery.
"""
from __future__ import annotations

from contextvars import ContextVar
from functools import wraps
import inspect
import logging
from typing import Any, Callable

logger = logging.getLogger(__name__)

MARK = "_dd_rich_format"
FEATURE = "cron_delivery_handler"
STATUS: dict[str, str] = {}
_WARNED: set[str] = set()
_delivery = ContextVar('telegram_rich_replies_delivery', default=None)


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
    code = _code(deliver_result)
    return bool(code and "delivery_handler" in code.co_consts)


def run_handler(job: dict, target: dict, content: Any, user_cfg: Any, for_failure: bool,
                delivery_errors: list, note_error: Callable) -> bool:
    """The dd hunk, verbatim in behaviour. Returns True when the target was handled."""
    cron = user_cfg.get('cron') if isinstance(user_cfg, dict) else None
    handler_path = cron.get('delivery_handler') if isinstance(cron, dict) else None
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


def _bind_delivery(module: Any, deliver: Callable) -> Callable:
    signature = inspect.signature(deliver)
    if not {'job', 'content', 'for_failure'} <= signature.parameters.keys():
        raise ValueError('unsupported cron delivery signature')

    @wraps(deliver)
    def scoped(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        values = bound.arguments
        token = _delivery.set((values['job'], values['content'], values['for_failure']))
        try:
            return deliver(*args, **kwargs)
        finally:
            _delivery.reset(token)
    return scoped


def make_wrapper(module: Any, stock: Callable) -> Callable:
    @wraps(stock)
    def _prepare_target_delivery(job, target, *args: Any, **kwargs: Any):
        if not _profile_on():
            return stock(job, target, *args, **kwargs)
        scope = _delivery.get()
        if scope is None or scope[0] is not job:
            _warn_once('scope', 'No matching cron job context; using stock delivery')
            return stock(job, target, *args, **kwargs)
        errors = kwargs['delivery_errors']
        _, content, failure = scope
        try:
            cfg = module._sched.load_config()
            content = module._redact_cron_payload(content, 'delivery content')
        except Exception as exc:
            module._note_target_error(job, f'cron policy unavailable ({type(exc).__name__})', errors)
            return None
        if run_handler(job, target, content, cfg, failure, errors, module._note_target_error):
            return None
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
            logger.warning("telegram-rich-replies: %s, cron handler off", STATUS["cron"])
            return STATUS["cron"]
        if getattr(stock, MARK, False):
            return STATUS.setdefault("cron", "installed")
        if core_has_handler(module._deliver_result):
            STATUS["cron"] = "core-patch"
            logger.info("telegram-rich-replies: core still has cron.delivery_handler, plugin idle for cron")
            return STATUS["cron"]
        if not calls_prepare(module._deliver_result):
            STATUS["cron"] = "incompatible: _deliver_result no longer calls _prepare_target_delivery"
            logger.warning("telegram-rich-replies: %s, cron handler off (stock delivery)", STATUS["cron"])
            return STATUS["cron"]
        deliver = module._deliver_result
        scoped = _bind_delivery(module, deliver)
        wrapper = make_wrapper(module, stock)
        setattr(wrapper, MARK, True)
        # scheduler imports this function by value. Update only its original binding.
        scheduler = module._sched
        if not callable(module._redact_cron_payload) or not callable(scheduler.load_config):
            raise ValueError('unsupported cron policy interface')
        if getattr(scheduler, '_deliver_result', None) is deliver:
            scheduler._deliver_result = scoped
        module._deliver_result = scoped
        module._prepare_target_delivery = wrapper
        STATUS["cron"] = "installed"
        logger.info("telegram-rich-replies: cron.delivery_handler installed")
    except Exception as exc:  # noqa: BLE001
        STATUS["cron"] = f"error: {type(exc).__name__}"
        logger.warning("telegram-rich-replies: cron install failed (%s)", type(exc).__name__)
    return STATUS["cron"]
