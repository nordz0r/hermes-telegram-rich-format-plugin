"""plugin.yaml must parse the way Hermes parses it (yaml.safe_load) and match the package."""
import pathlib

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_manifest_parses_like_hermes():
    m = yaml.safe_load((ROOT / "plugin.yaml").read_text(encoding="utf-8"))
    assert m["name"] == "telegram-rich-replies"
    assert m["manifest_version"] == 2 and m["api_version"] == 1
    assert m['config_schema']['publish_media']['default'] is False
    assert m['config_schema']['prlens_placeholder']['default'] is False
    assert (ROOT / "__init__.py").is_file()


def test_plugin_name_matches_profile_gate():
    from telegram_rich_replies import profile
    m = yaml.safe_load((ROOT / "plugin.yaml").read_text(encoding="utf-8"))
    assert profile.PLUGIN_NAME == m["name"]
