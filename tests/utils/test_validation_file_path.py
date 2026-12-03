"""Tests for ValidationHelper.validate_file_path containment checks."""
from pathlib import Path as _TestPath
import os
import sys

import pytest

ROOT = _TestPath(__file__).resolve().parents[2]
SRC_PATH = ROOT / 'src'
if str(SRC_PATH) not in sys.path:
    sys.path.insert(0, str(SRC_PATH))

from code_index_mcp.utils.validation import ValidationHelper

DENIED = "Access denied. File path must be within project directory."


def _symlink(target, link):
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this platform")


def test_accepts_file_inside_project(tmp_path):
    base = tmp_path / "proj"
    (base / "src").mkdir(parents=True)
    (base / "src" / "main.py").write_text("print('hi')\n")
    assert ValidationHelper.validate_file_path("src/main.py", str(base)) is None


def test_accepts_symlink_to_directory_inside_project(tmp_path):
    base = tmp_path / "proj"
    (base / "real").mkdir(parents=True)
    (base / "real" / "a.py").write_text("x = 1\n")
    _symlink(base / "real", base / "alias")
    assert ValidationHelper.validate_file_path("alias/a.py", str(base)) is None


def test_rejects_symlink_to_sibling_sharing_name_prefix(tmp_path):
    # Issue #137: root "proj" and sibling "proj_escape" share a string prefix
    base = tmp_path / "proj"
    base.mkdir()
    escape = tmp_path / "proj_escape"
    escape.mkdir()
    (escape / "secret.txt").write_text("SECRET_MARKER\n")
    _symlink(escape, base / "link")
    assert ValidationHelper.validate_file_path("link/secret.txt", str(base)) == DENIED


def test_rejects_symlink_to_unrelated_directory(tmp_path):
    base = tmp_path / "proj"
    base.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "secret.txt").write_text("SECRET_MARKER\n")
    _symlink(outside, base / "link")
    assert ValidationHelper.validate_file_path("link/secret.txt", str(base)) == DENIED
