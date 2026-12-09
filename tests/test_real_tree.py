"""Optional: the full byte comparison on real Hermes trees (not in CI; needs a Hermes venv).

HERMES_TREE_PATCHED=<live dd tree copy> HERMES_TREE_CLEAN=<clean tree> HERMES_PYTHON=<venv python> pytest
"""
import os
import pathlib
import subprocess
import sys

import pytest

TOOLS = pathlib.Path(__file__).resolve().parents[1] / "tools"
PATCHED, CLEAN = os.environ.get("HERMES_TREE_PATCHED"), os.environ.get("HERMES_TREE_CLEAN")


@pytest.mark.skipif(not (PATCHED and CLEAN), reason="set HERMES_TREE_PATCHED and HERMES_TREE_CLEAN")
def test_clean_tree_plus_plugin_equals_patched_tree(tmp_path):
    py = os.environ.get("HERMES_PYTHON", sys.executable)
    ref, cand = tmp_path / "ref.json", tmp_path / "cand.json"
    subprocess.run([py, str(TOOLS / "probe.py"), PATCHED, str(ref)], check=True)
    subprocess.run([py, str(TOOLS / "probe.py"), CLEAN, str(cand), "--plugin", str(TOOLS.parent)], check=True)
    subprocess.run([sys.executable, str(TOOLS / "compare.py"), str(ref), str(cand)], check=True)
