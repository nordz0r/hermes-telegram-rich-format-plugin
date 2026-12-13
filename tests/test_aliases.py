"""PR Lens / PaperBanana helpers: served by the plugin only when the core tree lacks them."""
import sys


def test_plugin_serves_missing_helpers_under_gateway_names():
    from telegram_rich_replies import aliases
    result = aliases.ensure()
    assert set(result) == set(aliases.MODULES)
    assert all(v in ("plugin", "core") for v in result.values())
    import gateway.prlens_placeholder as pp
    from gateway import pr_lens_publish
    assert pr_lens_publish.redact_pr_lens("a\nPRLENS:/tmp/x.gif") != "a\nPRLENS:/tmp/x.gif"
    assert sys.modules["gateway.prlens_sanitize"] is not None and pp is sys.modules["gateway.prlens_placeholder"]


def test_second_call_reports_core():
    from telegram_rich_replies import aliases
    aliases.ensure()
    assert set(aliases.ensure().values()) == {"core"}
