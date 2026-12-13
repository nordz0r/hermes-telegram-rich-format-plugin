"""Per-profile opt-in, read from the profile's own config.yaml (cached by mtime).

The plugin is process-wide once loaded (the shared gateway serves every profile), so each adapter
re-checks its own profile home on every call. Disabling the plugin in a profile's config therefore
takes effect without a gateway restart.
"""
from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

PLUGIN_NAME = "telegram-rich-replies"

_cache: dict[str, tuple[tuple[int, ...], dict]] = {}
_lock = threading.Lock()


def _names(value: Any) -> set[str]:
    if isinstance(value, str):
        return {value}
    if isinstance(value, (list, tuple, set)):
        return {str(v) for v in value}
    return set()


def _safe_load(text: str) -> Any:
    """Hermes' own safe YAML reader (the gateway venv may lack PyYAML); PyYAML as a fallback."""
    try:
        from utils.files import fast_safe_load
    except Exception:  # noqa: BLE001
        import yaml
        return yaml.safe_load(text)
    return fast_safe_load(text)


def _read(home: Path) -> dict:
    """Parsed config.yaml of *home*; {} when missing or unreadable (fail closed)."""
    path = home / "config.yaml"
    try:
        st = path.stat()
        stamp = st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
    except OSError:
        return {}
    key = str(path)
    with _lock:
        hit = _cache.get(key)
        if hit and hit[0] == stamp:
            return hit[1]
    try:
        data = _safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            data = {}
    except Exception as exc:  # noqa: BLE001
        logger.debug("telegram-rich-replies: config unreadable for %s (%s)", home, type(exc).__name__)
        data = {}
    with _lock:
        _cache[key] = (stamp, data)
    return data


def settings_of(home: Optional[os.PathLike]) -> Optional[dict]:
    """Plugin settings for *home* when the plugin is enabled there, else None."""
    if home is None:
        return None
    cfg = _read(Path(home))
    plugins = cfg.get("plugins") if isinstance(cfg.get("plugins"), dict) else {}
    if PLUGIN_NAME not in _names(plugins.get("enabled")) or PLUGIN_NAME in _names(plugins.get("disabled")):
        return None
    entries = plugins.get("entries") if isinstance(plugins.get("entries"), dict) else {}
    entry = entries.get(PLUGIN_NAME) if isinstance(entries.get(PLUGIN_NAME), dict) else {}
    found = entry.get("settings") if isinstance(entry.get("settings"), dict) else {}
    return found


def feature_on(home: Optional[os.PathLike], feature: str) -> bool:
    """True when the plugin is enabled for *home* and ``settings.<feature>`` is not false."""
    found = settings_of(home)
    return found is not None and found.get(feature, True) is True


def publication_enabled(home: Optional[os.PathLike]) -> bool:
    settings = settings_of(home)
    return (settings is not None and settings.get('telegram', True) is True
            and settings.get('publish_media') is True)


def clear_cache() -> None:
    with _lock:
        _cache.clear()
