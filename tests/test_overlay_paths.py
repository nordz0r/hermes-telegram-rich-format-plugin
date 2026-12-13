"""prlens_sanitize finds the schema without a hard-coded /root path."""
import importlib.util
import json
import os
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "overlay" / "prlens_sanitize.py"
REL = "node_modules/@coldtea/pr-lens-schema/json-schema/graph-doc.schema.json"


def load(name="sanitize_under_test"):
    spec = importlib.util.spec_from_file_location(name, SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_no_hardcoded_root_path():
    assert "/root" not in SRC.read_text(encoding="utf-8")


def test_env_override_wins(tmp_path, monkeypatch):
    schema = tmp_path / "cache" / REL
    schema.parent.mkdir(parents=True)
    schema.write_text(json.dumps({"type": "object"}), encoding="utf-8")
    monkeypatch.setenv("PR_LENS_DIAGRAMS_CACHE", str(tmp_path / "cache"))
    mod = load()
    assert mod.SCHEMA_CANDIDATES[0] == schema
    assert mod.load_schema() == {"type": "object"}


def test_home_and_account_home_are_candidates_even_when_home_is_redirected(tmp_path, monkeypatch):
    monkeypatch.delenv("PR_LENS_DIAGRAMS_CACHE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "profile-home"))
    mod = load()
    expect_account = pathlib.Path(__import__("pwd").getpwuid(os.getuid()).pw_dir) / ".cache/pr-lens-diagrams" / REL
    assert mod.SCHEMA_CANDIDATES[0] == tmp_path / "profile-home" / ".cache/pr-lens-diagrams" / REL
    assert expect_account in mod.SCHEMA_CANDIDATES
