from pathlib import Path

import pytest

from code_index_mcp.indexing.shallow_index_manager import ShallowIndexManager
from code_index_mcp.indexing.sqlite_index_manager import _compile_glob_regex


@pytest.fixture()
def temp_manager(tmp_path):
    project = Path("test/sample-projects/python/user_management").resolve()
    m = ShallowIndexManager()
    assert m.set_project_path(str(project))
    assert m.build_index()
    assert m.load_index()
    yield m
    m.cleanup()


def test_simple_filename_triggers_recursive(temp_manager):
    res = temp_manager.find_files("user.py")
    assert "models/user.py" in res


def test_case_insensitive(temp_manager):
    res = temp_manager.find_files("USER.PY")
    assert "models/user.py" in [p.lower() for p in res]


def test_pattern_with_slash_not_lenient(temp_manager):
    res = temp_manager.find_files("models/user.py")
    assert res == ["models/user.py"]


def test_wildcard_all_unchanged(temp_manager):
    res = temp_manager.find_files("*")
    # sample project has 12 files
    assert len(res) == 12


def test_non_string_returns_empty(temp_manager):
    assert temp_manager.find_files(None) == []  # type: ignore[arg-type]


@pytest.mark.parametrize("compile_regex", [ShallowIndexManager._compile_glob_regex, _compile_glob_regex])
@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("**/*.py", ["main.py", "pkg/util.py", "pkg/sub/deep.py"]),
        ("**/main.py", ["main.py"]),
        ("pkg/**/*.py", ["pkg/util.py", "pkg/sub/deep.py"]),
        ("pkg/**/**/util.py", ["pkg/util.py"]),
        ("pkg/**", ["pkg/util.py", "pkg/sub/deep.py"]),
        ("*.py", ["main.py"]),
        ("pk**/deep.py", ["pkg/sub/deep.py"]),
    ],
)
def test_double_star_matches_zero_or_more_directories(compile_regex, pattern, expected):
    files = ["main.py", "pkg/util.py", "pkg/sub/deep.py", "pkgs.txt"]
    regex = compile_regex(pattern)
    assert [f for f in files if regex.match(f)] == expected


def test_find_files_double_star_includes_root(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "main.py").write_text("\n", encoding="utf-8")
    (tmp_path / "pkg" / "util.py").write_text("\n", encoding="utf-8")
    m = ShallowIndexManager()
    assert m.set_project_path(str(tmp_path))
    assert m.build_index()
    assert m.load_index()
    try:
        assert sorted(m.find_files("**/*.py")) == ["main.py", "pkg/util.py"]
    finally:
        m.cleanup()
