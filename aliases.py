"""Serve the dd PR Lens / PaperBanana helpers as ``gateway.<name>`` when the core tree lacks them.

Today these four files are copied into the Hermes tree by the IaC overlay; every Hermes update
replaces the tree. The plugin ships byte-identical copies (``overlay/``) and registers them under
the same import names only when the core does not provide them, so the telegram-rich plugin and
the adapter methods below keep importing ``gateway.pr_lens_publish`` unchanged.
"""
from __future__ import annotations

import importlib.util
import logging
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

OVERLAY_DIR = Path(__file__).resolve().parent / "overlay"
# prlens_placeholder imports prlens_sanitize relatively, so sanitize goes first.
MODULES = ("prlens_sanitize", "pr_lens_publish", "paperbanana_publish", "prlens_placeholder")


def _core_has(name: str) -> bool:
    full = f"gateway.{name}"
    if full in sys.modules:
        return True
    try:
        return importlib.util.find_spec(full) is not None
    except (ImportError, ValueError):
        return False


def ensure() -> dict[str, str]:
    """Register missing modules; returns name -> "core" | "plugin" | "error:<Type>"."""
    result: dict[str, str] = {}
    try:
        import gateway  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        return {name: f"error:{type(exc).__name__}" for name in MODULES}
    for name in MODULES:
        if _core_has(name):
            result[name] = "core"
            continue
        full = f"gateway.{name}"
        try:
            spec = importlib.util.spec_from_file_location(full, OVERLAY_DIR / f"{name}.py")
            module = importlib.util.module_from_spec(spec)
            module.__package__ = "gateway"
            sys.modules[full] = module
            spec.loader.exec_module(module)
            setattr(sys.modules["gateway"], name, module)
            result[name] = "plugin"
        except Exception as exc:  # noqa: BLE001
            sys.modules.pop(full, None)
            result[name] = f"error:{type(exc).__name__}"
            logger.warning("telegram-rich-replies: could not provide gateway.%s (%s)", name, type(exc).__name__)
    return result
