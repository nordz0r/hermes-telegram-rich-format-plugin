"""Install, per-profile gating, composition with telegram-rich, and soft degradation."""
import asyncio

import pytest

from conftest import ENABLED, write_config
from fakes import make_adapter_class

EMOJI = '<tg-emoji emoji-id="5368324170671202286">👍</tg-emoji>'


def test_install_is_idempotent(home):
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class()
    assert telegram_patch.install(cls) == "installed"
    wrapped = cls._send_text_locked
    assert telegram_patch.install(cls) == "installed"
    assert cls._send_text_locked is wrapped


def test_core_patch_still_present_means_idle(home):
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class(core_patched=True)
    assert telegram_patch.core_patch_missing(cls) == []
    stock = cls.__dict__["_needs_rich_rendering"]
    assert telegram_patch.install(cls) == "core-patch"
    assert cls.__dict__["_needs_rich_rendering"] is stock


@pytest.mark.parametrize("missing", ["_send_text_locked", "send_draft", "_send_flood_cooldown_remaining"])
def test_changed_core_keeps_the_stock_adapter(home, missing):
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class(drop=(missing,))
    assert telegram_patch.install(cls).startswith("incompatible")
    assert not hasattr(cls, "_prepare_pr_lens")


def test_sync_send_on_new_core_is_incompatible(home):
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class()
    cls._send_text_locked = lambda self, chat_id, content, reply_to, metadata: None
    assert "not async" in telegram_patch.install(cls)


def test_profile_without_the_plugin_gets_stock_behaviour(home, tmp_path):
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class()
    telegram_patch.install(cls)
    other = tmp_path / "other"
    write_config(other, "plugins:\n  enabled: [telegram-rich]\n")
    assert cls(home)._needs_rich_rendering(EMOJI) is True
    assert cls(other)._needs_rich_rendering(EMOJI) is False


def test_disable_in_config_is_live_without_restart(home):
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class()
    telegram_patch.install(cls)
    a = cls(home)
    assert a._needs_rich_rendering(EMOJI) is True
    write_config(home, ENABLED + "  disabled: [telegram-rich-replies]\n")
    assert a._needs_rich_rendering(EMOJI) is False
    write_config(home, ENABLED + "  entries:\n    telegram-rich-replies:\n      settings:\n        telegram: false\n")
    assert a._needs_rich_rendering(EMOJI) is False
    write_config(home, ENABLED)
    assert a._needs_rich_rendering(EMOJI) is True


def test_broken_config_fails_closed(home):
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class()
    telegram_patch.install(cls)
    write_config(home, "plugins: [unclosed\n")
    assert cls(home)._needs_rich_rendering(EMOJI) is False


def test_inactive_profile_never_publishes_a_marker(home, tmp_path):
    """telegram-rich calls _prepare_pr_lens directly; a profile without the plugin only redacts."""
    from telegram_rich_replies import aliases, telegram_patch
    aliases.ensure()
    cls = make_adapter_class()
    telegram_patch.install(cls)
    other = tmp_path / "other"
    write_config(other, "plugins:\n  enabled: []\n")
    out = asyncio.run(cls(other)._prepare_pr_lens("x\nPRLENS:/tmp/a.gif", publish=True))
    assert "PRLENS" not in out and "/tmp/a.gif" not in out


def test_plain_rich_opt_out_and_profile_boundary(home, tmp_path):
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class()
    telegram_patch.install(cls)
    a = cls(home)
    assert a._needs_rich_rendering('plain')
    assert not cls(tmp_path / 'disabled')._needs_rich_rendering('plain')
    write_config(home, ENABLED + '  entries:\n    telegram-rich-replies:\n      settings: {rich_all: false}\n')
    assert not a._needs_rich_rendering('plain')
    assert a._needs_rich_rendering(EMOJI)


def test_publication_requires_explicit_consent(home, monkeypatch):
    from telegram_rich_replies import aliases, telegram_patch
    aliases.ensure()
    from gateway import pr_lens_publish
    calls = []
    monkeypatch.setattr(pr_lens_publish, 'prepare_pr_lens', lambda *args, **kw: calls.append(kw) or 'posted')
    cls = make_adapter_class()
    telegram_patch.install(cls)
    a = cls(home)
    marker = 'PRLENS:/tmp/sensitive.gif'
    assert '/tmp/' not in asyncio.run(a._prepare_pr_lens(marker))
    write_config(home, ENABLED + '  entries:\n    telegram-rich-replies:\n      settings: {publish_media: true}\n')
    asyncio.run(a._send_text_locked('1', marker, None, {'_interim_send': True}))
    assert not calls
    a.config.extra['pr_lens_publish'] = False
    assert '/tmp/' not in asyncio.run(a._prepare_pr_lens(marker))
    assert not calls


def test_flood_refusal_does_not_touch_the_text(home):
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class()
    telegram_patch.install(cls)
    a = cls(home)
    a.cooldown = 5.0
    asyncio.run(a._send_text_locked("1", "PRLENS:/tmp/a.gif", None, None))
    # nothing is published for a send the stock method refuses; the marker is redacted, never passed raw
    assert len(a.calls) == 1 and a.calls[0][0] == "refused"
    assert "PRLENS" not in a.calls[0][1] and "/tmp/a.gif" not in a.calls[0][1]


def test_skipped_interim_edit_is_redacted_not_published(home):
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class()
    telegram_patch.install(cls)
    a = cls(home)
    a.slot_busy = True
    asyncio.run(a.edit_message("1", "2", "PRLENS:/tmp/a.gif", finalize=False))
    # our wrapper no longer guesses whether the stock method will skip: interim text is always redacted
    assert len(a.calls) == 1 and a.calls[0][0] == "skipped"
    assert "PRLENS" not in a.calls[0][1] and "/tmp/a.gif" not in a.calls[0][1]


def test_composes_under_a_telegram_rich_style_subclass(home):
    """telegram-rich swaps the instance class to Rich<cls>(mixin, cls); our wrappers sit on cls."""
    from telegram_rich_replies import aliases, telegram_patch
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
    import telegram_rich_replies
    telegram_rich_replies.register(type("Ctx", (), {"get_config": lambda self, k, d=None: d})())
    assert "cron" in telegram_rich_replies.status()


# --- B1: transparent wrappers -------------------------------------------------------------------

def test_new_core_parameter_is_forwarded_not_a_type_error(home):
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class(extra_param=True)
    assert telegram_patch.install(cls) == "installed"
    a = cls(home)

    async def run():
        assert await a._send_text_locked("1", "hi", None, None, thread_hint="t1") == "sent"
        assert await a._send_text_locked("1", "PRLENS:/tmp/a.gif", None, {"expect_edits": True}, thread_hint="t2") == "sent"
        assert await a.send_draft("1", 7, "hello", None, thread_hint="t3") == "drafted"
        assert await a.send_draft("1", 7, "hello", thread_hint="t4") == "drafted"
    asyncio.run(run())
    hints = [c[1] for c in a.calls if c[0] == "thread_hint"]
    assert hints == ["t1", "t2", "t3", "t4"]
    assert all("PRLENS" not in c[1] for c in a.calls if c[0] in ("send", "draft"))


def test_wrappers_accept_keyword_calls_and_unknown_kwargs_reach_the_stock_error(home):
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class()
    telegram_patch.install(cls)
    a = cls(home)
    asyncio.run(a._send_text_locked(chat_id="1", content="PRLENS:/tmp/a.gif", reply_to=None, metadata=None))
    assert "PRLENS" not in a.calls[-1][1]
    with pytest.raises(TypeError, match="thread_hint"):  # the stock method judges what it cannot accept
        asyncio.run(a._send_text_locked("1", "x", None, None, thread_hint="t"))
    with pytest.raises(TypeError):
        a._needs_rich_rendering()


def test_wrappers_keep_async_and_sync_kinds(home):
    import inspect
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class()
    telegram_patch.install(cls)
    assert not inspect.iscoroutinefunction(cls._needs_rich_rendering)
    for name in ("_send_text_locked", "edit_message", "send_draft"):
        assert inspect.iscoroutinefunction(getattr(cls, name))


# --- B1: atomic, idempotent install -------------------------------------------------------------

def _snapshot(cls):
    return {k: v for k, v in cls.__dict__.items() if not k.startswith("__")}


@pytest.mark.parametrize("refused", ["_send_text_locked", "send_draft", "_dd_rich_format", "edit_message",
                                     "_needs_rich_rendering", "_prepare_paperbanana"])
def test_failed_setattr_rolls_back_everything(home, refused, caplog):
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class(refuse=(refused,))
    before = _snapshot(cls)
    with caplog.at_level("WARNING"):
        status = telegram_patch.install(cls)
    assert status.startswith("incompatible: install failed") and "rolled back" in status
    assert _snapshot(cls) == before          # not one attribute left behind
    assert "rolled back" in caplog.text and "stock adapter kept" in caplog.text
    assert "installed on" not in caplog.text
    # the adapter still works as stock
    a = cls(home)
    assert asyncio.run(a._send_text_locked("1", "PRLENS:/tmp/a.gif", None, None)) == "sent"
    assert a.calls == [("send", "PRLENS:/tmp/a.gif")]


def test_rollback_that_fails_is_reported_honestly(home, caplog):
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class(refuse=("send_draft",), refuse_del=("_prepare_pr_lens",))
    with caplog.at_level("WARNING"):
        status = telegram_patch.install(cls)
    assert status.startswith("error:") and "rollback failed for _prepare_pr_lens" in status
    assert "partially patched" in caplog.text


def test_install_twice_wraps_once(home):
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class()
    stock = {n: cls.__dict__[n] for n in telegram_patch._WRAPPERS}
    assert telegram_patch.install(cls) == "installed"
    first = {n: cls.__dict__[n] for n in telegram_patch._WRAPPERS}
    assert telegram_patch.install(cls) == "installed"
    assert {n: cls.__dict__[n] for n in telegram_patch._WRAPPERS} == first
    for n, fn in first.items():
        assert fn.__wrapped__ is stock[n] and getattr(fn, telegram_patch.MARK) is True


def test_install_without_the_class_marker_still_never_wraps_twice(home):
    """The class marker is set last; if it is missing (an earlier run died or it was cleared), the
    marker on each wrapper still stops a second layer."""
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class()
    stock = {n: cls.__dict__[n] for n in telegram_patch._WRAPPERS}
    telegram_patch.install(cls)
    type.__delattr__(cls, telegram_patch.MARK)
    telegram_patch.STATUS.clear()
    assert telegram_patch.install(cls) == "installed"
    for n in telegram_patch._WRAPPERS:
        assert cls.__dict__[n].__wrapped__ is stock[n]
    a = cls(home)
    asyncio.run(a._send_text_locked("1", "PRLENS:/tmp/a.gif", None, None))
    assert len(a.calls) == 1


# --- N2: partial core patch ---------------------------------------------------------------------

PARTS = ["init", "rich", "send", "edit", "draft", "def_pr_lens", "def_paperbanana"]


@pytest.mark.parametrize("missing", PARTS)
def test_partial_core_patch_is_loud_and_covered(home, missing, caplog):
    """One hunk missing from an otherwise patched core: the plugin wraps on top (the marker must never
    reach Telegram), says so at WARNING level, and reports a distinct status."""
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class(core_patched=True, core_missing=(missing,))
    assert telegram_patch.core_patch_missing(cls)
    with caplog.at_level("WARNING"):
        status = telegram_patch.install(cls)
    assert status.startswith("installed (core partial: ")
    assert "only part of the dd core patch" in caplog.text
    a = cls(home)
    a.cooldown = None

    async def run():
        await a._send_text_locked("1", "x\nPRLENS:/tmp/a.gif", None, None)
        await a.edit_message("1", "2", "x\nPRLENS:/tmp/a.gif", finalize=False)
        await a.send_draft("1", 3, "x\nPRLENS:/tmp/a.gif")
    asyncio.run(run())
    assert a.calls and all("/tmp/a.gif" not in str(c) for c in a.calls)


def test_partial_core_patch_keeps_the_core_helper_it_has(home):
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class(core_patched=True, core_missing=("send",))
    core_fn = cls.__dict__["_prepare_pr_lens"]
    telegram_patch.install(cls)
    assert cls.__dict__["_prepare_pr_lens"] is core_fn
    assert "_prepare_paperbanana" in cls.__dict__


def test_stock_class_has_every_part_missing_and_installs_clean(home, caplog):
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class()
    assert len(telegram_patch.core_patch_missing(cls)) == telegram_patch._core_patch_signals()
    with caplog.at_level("WARNING"):
        assert telegram_patch.install(cls) == "installed"
    assert "only part" not in caplog.text
