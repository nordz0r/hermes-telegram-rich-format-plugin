"""Byte-for-byte equivalence with the dd core patch on real dd replies.

Golden values were recorded from the live dd tree (patched adapter.py, sha256 ac1e1785…) by
tools/probe.py. Here the plugin runs against a stand-in adapter; tools/compare.py does the same
against the real Hermes trees (see README, «Как проверено»).
"""
import asyncio
import hashlib
import shutil
from pathlib import Path

import pytest

from fakes import GOLDEN, make_adapter_class

MEDIA = Path(__file__).resolve().parents[1] / "tools" / "media"
CASES = sorted(GOLDEN["cases"])


def fake_upload(data, proxy, trust_env):
    kind = "mp4" if data[4:8] == b"ftyp" else ("png" if data.startswith(b"\x89PNG") else "gif")
    return f"https://www.jpg.wtf/{hashlib.sha256(data).hexdigest()[:12]}.{kind}"


@pytest.fixture
def dd_home(monkeypatch, tmp_path):
    HOME = tmp_path / "ddrf-probe" / "home"  # the golden values do not depend on the path
    (HOME / "cache" / "scratch").mkdir(parents=True)
    for f in MEDIA.iterdir():
        shutil.copy(f, HOME / "cache" / "scratch" / f.name)
    from conftest import ENABLED, write_config
    write_config(HOME, ENABLED + '  entries:\n    telegram-rich-replies:\n      settings: {rich_all: false, publish_media: true}\n')
    monkeypatch.setenv("HERMES_HOME", str(HOME))
    import telegram_rich_replies
    from telegram_rich_replies import aliases, profile
    aliases.ensure()
    import gateway.paperbanana_publish as pbp
    import gateway.pr_lens_publish as plp
    monkeypatch.setattr(plp, "_upload", fake_upload)
    monkeypatch.setattr(pbp, "_upload", fake_upload)
    profile.clear_cache()
    yield HOME


def _content(home, key):
    return GOLDEN["cases"][key]["content"].replace("{SCRATCH}", str(home / "cache" / "scratch"))


def _reset_cache(home):
    for p in (home / "cache").iterdir():
        if p.name != "scratch":
            shutil.rmtree(p, ignore_errors=True)


@pytest.mark.parametrize("key", CASES)
def test_rich_decision_matches_patch(dd_home, key):
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class()
    assert telegram_patch.install(cls) == "installed"
    assert cls(dd_home)._needs_rich_rendering(_content(dd_home, key)) is GOLDEN["cases"][key]["rich_patched"]


@pytest.mark.parametrize("publish", [True, False], ids=["final", "preview"])
@pytest.mark.parametrize("key", CASES)
def test_prepared_text_matches_patch(dd_home, key, publish):
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class()
    telegram_patch.install(cls)
    a = cls(dd_home)
    _reset_cache(dd_home)

    async def run():
        text = await a._prepare_pr_lens(_content(dd_home, key), publish=publish)
        return await a._prepare_paperbanana(text, publish=publish)
    want = GOLDEN["cases"][key]["prepared_publish" if publish else "prepared_preview"]
    assert asyncio.run(run()).encode() == want.encode()


@pytest.mark.parametrize("key", CASES)
def test_send_edit_draft_hand_the_patched_text_to_the_transport(dd_home, key):
    """The dd hunk prepares send (publish unless expect_edits), final edit (publish), interim edit and
    draft (redact only). The text the stock transport receives must be the golden bytes."""
    from telegram_rich_replies import telegram_patch
    cls = make_adapter_class()
    telegram_patch.install(cls)
    case = GOLDEN["cases"][key]
    a = cls(dd_home)

    async def run():
        _reset_cache(dd_home)
        await a.send_text("12345", _content(dd_home, key))
        _reset_cache(dd_home)
        await a._send_text_locked("12345", _content(dd_home, key), None, {"expect_edits": True})
        _reset_cache(dd_home)
        await a.edit_message("12345", "1", _content(dd_home, key), finalize=True)
        await a.edit_message("12345", "1", _content(dd_home, key), finalize=False)
        await a.send_draft("12345", 1, _content(dd_home, key))
    cls.send_text = lambda self, chat_id, content: self._send_text_locked(chat_id, content, None, None)
    asyncio.run(run())
    assert a.calls == [
        ("send", case["prepared_publish"]),
        ("send", case["prepared_preview"]),
        ("edit", case["prepared_publish"], True),
        ("edit", case["prepared_preview"], False),
        ("draft", case["prepared_preview"]),
    ]


def test_helper_modules_are_byte_identical_to_the_dd_overlay():
    """sha256 of gateway/*.py in the live dd workspace and IaC overlay (09.12.2026).

    One deliberate difference: prlens_sanitize.py no longer hard-codes /root/.cache (the live file has
    sha256 bc4b58e3…); the schema candidates are derived from the environment and the account home,
    which resolve to the same path on dd. Everything else in the file is unchanged.
    """
    want = {
        "pr_lens_publish.py": "5df952f853e5f08b1090e480052a8ba50863add1f071b63502034ec891f29ac6",
        "paperbanana_publish.py": "cac75236c44a9df098a83fee329a9ebd5d0f941b6d7907c53a049106cb27f18e",
        "prlens_placeholder.py": "f9e75b259b53ac1972d4a2925f5cdc212b167d266a38299eee56c05c57ebdd9a",
        "prlens_sanitize.py": "10d01b686914e87ba7f3ba79478d5641f6d131503be80cbe3cbe6966c8d81d62",  # see below
    }
    overlay = Path(__file__).resolve().parents[1] / "overlay"
    assert {n: hashlib.sha256((overlay / n).read_bytes()).hexdigest() for n in want} == want
