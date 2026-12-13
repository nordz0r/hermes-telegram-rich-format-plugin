"""Telegram Rich Replies: Telegram delivery and cron policy for Hermes."""
from __future__ import annotations

import logging
from typing import Any

from . import aliases, cron_patch, profile, telegram_patch

logger = logging.getLogger(__name__)
__all__ = ['register', 'status']


def status() -> dict[str, Any]:
    return {'telegram': dict(telegram_patch.STATUS), 'cron': dict(cron_patch.STATUS)}


def register(ctx: Any) -> None:
    """Install one bridge for deferred adapters and a separate cron target policy."""
    profile.clear_cache()
    aliases.ensure()
    if telegram_patch.patch_registry():
        # Directly constructed adapters used outside the factory still need marker handling.
        telegram_patch.install_loaded()
    cron_patch.install()
    logger.info('Telegram Rich Replies: %s', status())
