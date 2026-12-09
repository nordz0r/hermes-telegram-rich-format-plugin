"""Install, per-profile gating, composition with telegram-rich, and soft degradation."""
import asyncio

import pytest

from conftest import ENABLED, write_config
from fakes import make_adapter_class

EMOJI = '<tg-emoji emoji-id="5368324170671202286">👍</tg-emoji>'


def test_install_is_idempotent(home):
    from dd_rich_format import telegram_patch
    cls = make_adapter_class()
    assert telegram_patch.install(cls) == "installed"
    wrapped = cls._send_text_locked
    assert telegram_patch.install(cls) == "installed"
    assert cls._send_text_locked is wrapped


def test_core_patch_still_present_means_idle(home):
    from dd_rich_format import telegram_patch
    cls = make_adapter_class(core_patched=True)
    stock = cls.__dict__["_needs_rich_rendering"]
    assert telegram_patch.install(cls) == "core-patch"
    assert cls.__dict__["_needs_rich_rendering"] is stock


@pytest.mark.parametrize("missing", ["_send_text_locked", "send_draft", "_send_flood_cooldown_remaining"])
def test_changed_core_keeps_the_stock_adapter(home, missing):
    from dd_rich_format import telegram_patch
    cls = make_adapter_class(drop=(missing,))
    assert telegram_patch.install(cls).startswith("incompatible")
    assert not hasattr(cls, "_prepare_pr_lens")


def test_sync_send_on_new_core_is_incompatible(home):
    from dd_rich_format import telegram_patch
    cls = make_adapter_class()
    cls._send_text_locked = lambda self, chat_id, content, reply_to, metadata: None
    assert "not async" in telegram_patch.install(cls)


def test_profile_without_the_plugin_gets_stock_behaviour(home, tmp_path):
    from dd_rich_format import telegram_patch
    cls = make_adapter_class()
    telegram_patch.install(cls)
    other = tmp_path / "other"
    write_config(other, "plugins:\n  enabled: [telegram-rich]\n")
    assert cls(home)._needs_rich_rendering(EMOJI) is True
    assert cls(other)._needs_rich_rendering(EMOJI) is False


def test_disable_in_config_is_live_without_restart(home):
    from dd_rich_format import telegram_patch
    cls = make_adapter_class()
    telegram_patch.install(cls)
    a = cls(home)
    assert a._needs_rich_rendering(EMOJI) is True
    write_config(home, ENABLED + "  disabled: [dd-rich-format]\n")
    assert a._needs_rich_rendering(EMOJI) is False
    write_config(home, ENABLED + "  entries:\n    dd-rich-format:\n      settings:\n        telegram: false\n")
    assert a._needs_rich_rendering(EMOJI) is False
    write_config(home, ENABLED)
    assert a._needs_rich_rendering(EMOJI) is True


def test_broken_config_fails_closed(home):
    from dd_rich_format import telegram_patch
    cls = make_adapter_class()
    telegram_patch.install(cls)
    write_config(home, "plugins: [unclosed\n")
    assert cls(home)._needs_rich_rendering(EMOJI) is False


def test_inactive_profile_never_publishes_a_marker(home, tmp_path):
    """telegram-rich calls _prepare_pr_lens directly; a profile without the plugin only redacts."""
    from dd_rich_format import aliases, telegram_patch
    aliases.ensure()
    cls = make_adapter_class()
    telegram_patch.install(cls)
    other = tmp_path / "other"
    write_config(other, "plugins:\n  enabled: []\n")
    out = asyncio.run(cls(other)._prepare_pr_lens("x\nPRLENS:/tmp/a.gif", publish=True))
    assert "PRLENS" not in out and "/tmp/a.gif" not in out


def test_flood_refusal_does_not_touch_the_text(home):
    from dd_rich_format import telegram_patch
    cls = make_adapter_class()
    telegram_patch.install(cls)
    a = cls(home)
    a.cooldown = 5.0
    asyncio.run(a._send_text_locked("1", "PRLENS:/tmp/a.gif", None, None))
    assert a.calls == [("refused", "PRLENS:/tmp/a.gif")]


def test_skipped_interim_edit_is_not_prepared(home):
    from dd_rich_format import telegram_patch
    cls = make_adapter_class()
    telegram_patch.install(cls)
    a = cls(home)
    a.slot_busy = True
    asyncio.run(a.edit_message("1", "2", "PRLENS:/tmp/a.gif", finalize=False))
    assert a.calls == [("skipped", "PRLENS:/tmp/a.gif")]


def test_composes_under_a_telegram_rich_style_subclass(home):
    """telegram-rich swaps the instance class to Rich<cls>(mixin, cls); our wrappers sit on cls."""
    from dd_rich_format import aliases, telegram_patch
    aliases.ensure()
    cls = make_adapter_class()

    class Mixin:
        def _needs_rich_rendering(self, content):
            return super()._needs_rich_rendering(content)

        async def _prepare_pr_lens(self, content, *, publish=True):
            return await super()._prepare_pr_lens(content, publish=publish)

    a = cls(home)
    a.__class__ = type("RichTelegramAdapter", (Mixin, cls), {})
    assert telegram_patch.stock_class_of(a) is cls
    telegram_patch.install(cls)
    assert a._needs_rich_rendering(EMOJI) is True
    out = asyncio.run(a._prepare_pr_lens("PRLENS:/tmp/a.gif", publish=False))
    assert "PRLENS" not in out


def test_register_survives_a_host_without_gateway_registry(home):
    import dd_rich_format
    dd_rich_format.register(type("Ctx", (), {"get_config": lambda self, k, d=None: d})())
    assert "cron" in dd_rich_format.status()
