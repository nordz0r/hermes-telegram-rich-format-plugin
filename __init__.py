"""dd-rich-format: the dd Telegram rich formatting and cron delivery policy as a Hermes plugin.

Replaces three local core patches on dd (see README):

1. ``plugins/platforms/telegram/adapter.py`` rich hunks  -> ``telegram_patch``
2. ``cron/scheduler_delivery.py`` ``cron.delivery_handler`` -> ``cron_patch``
3. ``gateway/{pr_lens_publish,paperbanana_publish,prlens_placeholder,prlens_sanitize}.py`` overlay
   files in the core tree -> ``overlay/`` + ``aliases``

Enable per profile (``plugins.enabled``). Optional switches live under
``plugins.entries.dd-rich-format.settings``: ``telegram``, ``cron_delivery_handler`` (both default
true). Fail-open: any mismatch leaves the stock Hermes behaviour in place.
"""
from __future__ import annotations

import logging
from typing import Any

from . import aliases, cron_patch, profile, telegram_patch

logger = logging.getLogger(__name__)

__all__ = ["register", "status"]


def status() -> dict[str, Any]:
    return {"telegram": dict(telegram_patch.STATUS), "cron": dict(cron_patch.STATUS)}


def register(ctx: Any) -> None:
    """Process-wide install (idempotent); each call re-checks its own profile at run time."""
    try:
        provided = aliases.ensure()
        logger.info("dd-rich-format: gateway helper modules %s", provided)
    except Exception as exc:  # noqa: BLE001
        logger.warning("dd-rich-format: helper modules skipped (%s)", type(exc).__name__)
    try:
        telegram_patch.install_loaded()
        telegram_patch.patch_registry()
    except Exception as exc:  # noqa: BLE001
        logger.warning("dd-rich-format: telegram part skipped (%s)", type(exc).__name__)
    try:
        cron_patch.install()
    except Exception as exc:  # noqa: BLE001
        logger.warning("dd-rich-format: cron part skipped (%s)", type(exc).__name__)
    profile.clear_cache()
    logger.info("dd-rich-format: registered %s", status())
