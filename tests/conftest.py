"""Load the repo root as the package ``telegram_rich_replies`` and provide a minimal Hermes surface.

CI has no Hermes checkout. The fakes below expose only what the plugin touches: an empty
``gateway`` package (so the plugin must serve the PR Lens helpers itself), ``gateway.platforms.base``
helpers, and ``hermes_constants.get_hermes_home``. Real-tree checks live in ``tools/`` and
``test_real_tree.py`` (skipped unless HERMES_TREE_* is set).
"""
import importlib.util
import os
import pathlib
import sys
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
FAKE_GATEWAY_DIR = pathlib.Path(__file__).resolve().parent / "_fake_gateway"


def _install_fakes():
    if "gateway" not in sys.modules:
        gateway = types.ModuleType("gateway")
        gateway.__path__ = [str(FAKE_GATEWAY_DIR)]
        platforms = types.ModuleType("gateway.platforms")
        platforms.__path__ = []
        base = types.ModuleType("gateway.platforms.base")
        base.resolve_proxy_url = lambda env, target_hosts=None, configured=None: configured
        base.gateway_trust_env = lambda: True
        base.utf16_len = lambda s: len((s or "").encode("utf-16-le")) // 2
        sys.modules.update({"gateway": gateway, "gateway.platforms": platforms, "gateway.platforms.base": base})
        gateway.platforms = platforms
        platforms.base = base
    if "hermes_constants" not in sys.modules:
        hc = types.ModuleType("hermes_constants")
        hc.get_hermes_home = lambda: pathlib.Path(os.environ.get("HERMES_HOME", "/nonexistent"))
        sys.modules["hermes_constants"] = hc


def _load():
    if "telegram_rich_replies" in sys.modules:
        return sys.modules["telegram_rich_replies"]
    spec = importlib.util.spec_from_file_location(
        "telegram_rich_replies", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
    module = importlib.util.module_from_spec(spec)
    sys.modules["telegram_rich_replies"] = module
    spec.loader.exec_module(module)
    return module


FAKE_GATEWAY_DIR.mkdir(exist_ok=True)
_install_fakes()
_load()


def write_config(home: pathlib.Path, text: str) -> None:
    home.mkdir(parents=True, exist_ok=True)
    path = home / "config.yaml"
    path.write_text(text, encoding="utf-8")
    st = path.stat()  # make every rewrite visible to the mtime cache, even within one tick
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))


ENABLED = "plugins:\n  enabled: [telegram-rich-replies]\n"


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    write_config(h, ENABLED)
    monkeypatch.setenv("HERMES_HOME", str(h))
    from telegram_rich_replies import profile
    profile.clear_cache()
    yield h
    profile.clear_cache()


@pytest.fixture(autouse=True)
def _fresh_plugin_state():
    """STATUS and the warn-once memory are process-wide; every test starts clean."""
    from telegram_rich_replies import cron_patch, telegram_patch
    for mod in (telegram_patch, cron_patch):
        mod.STATUS.clear()
    telegram_patch._WARNED.clear()
    cron_patch._WARNED.clear()
    yield
