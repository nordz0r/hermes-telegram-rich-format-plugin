"""plugin.yaml must parse the way Hermes parses it (yaml.safe_load) and match the package."""
import pathlib

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_manifest_parses_like_hermes():
    m = yaml.safe_load((ROOT / "plugin.yaml").read_text(encoding="utf-8"))
    assert m["name"] == "dd-rich-format"
    assert m["manifest_version"] == 2 and m["api_version"] == 1
    assert set(m["config_schema"]) == {"telegram", "cron_delivery_handler"}
    assert all(v["type"] == "bool" and v["default"] is True for v in m["config_schema"].values())
    assert (ROOT / "__init__.py").is_file()


def test_plugin_name_matches_profile_gate():
    from dd_rich_format import profile
    m = yaml.safe_load((ROOT / "plugin.yaml").read_text(encoding="utf-8"))
    assert profile.PLUGIN_NAME == m["name"]
