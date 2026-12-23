"""Every read of a project file must stay inside the real project root."""
import functools
import json
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from code_index_mcp.indexing.json_index_builder import JSONIndexBuilder
from code_index_mcp.indexing.shallow_index_manager import ShallowIndexManager
from code_index_mcp.indexing.sqlite_index_manager import SQLiteIndexManager
from code_index_mcp.search.base import parse_search_output
from code_index_mcp.search.basic import BasicSearchStrategy
from code_index_mcp.search.grep import GrepStrategy
from code_index_mcp.search.ripgrep import RipgrepStrategy
from code_index_mcp.search.ugrep import UgrepStrategy
from code_index_mcp.services import code_intelligence_service
from code_index_mcp.services.code_intelligence_service import CodeIntelligenceService
from code_index_mcp.services.file_service import FileService
from code_index_mcp.services.search_service import SearchService

INSIDE = "def inside_fn():\n    return 'MARKER inside'\n"
OUTSIDE = "def outside_fn():\n    return 'MARKER outside'\n"


def _symlink(target, link):
    try:
        os.symlink(target, link, target_is_directory=os.path.isdir(target))
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this platform")


def _ctx(base_path, strategy=None):
    settings = SimpleNamespace(
        load_config=lambda: {}, get_preferred_search_tool=lambda: strategy
    )
    lifespan = SimpleNamespace(base_path=str(base_path), settings=settings, file_count=0)
    return SimpleNamespace(request_context=SimpleNamespace(lifespan_context=lifespan))


@pytest.fixture(name="outside")
def _outside(tmp_path):
    outside = tmp_path / "proj_other"
    outside.mkdir()
    (outside / "ext.py").write_text(OUTSIDE)
    return outside


@pytest.fixture(name="project")
def _project(tmp_path, outside):
    """A project holding in-root links, links that leave the root, and bad links."""
    project = tmp_path / "proj"
    (project / "pkg").mkdir(parents=True)
    (project / "main.py").write_text(INSIDE)
    (project / "pkg" / "mod.py").write_text(INSIDE)
    _symlink(os.path.join("pkg", "mod.py"), project / "alias.py")
    _symlink("pkg", project / "pkg_alias")
    _symlink(outside / "ext.py", project / "escape.py")
    _symlink(outside, project / "escape_dir")
    _symlink("loop.py", project / "loop.py")
    _symlink("missing.py", project / "broken.py")
    return project


# --- files:// resource ---------------------------------------------------


@pytest.mark.parametrize("path", ["main.py", "alias.py", "pkg_alias/mod.py", "pkg/../main.py"])
def test_file_resource_reads_paths_inside_root(project, path):
    assert FileService(_ctx(project)).get_file_content(path) == INSIDE


@pytest.mark.parametrize("path", ["escape.py", "escape_dir/ext.py", "escape_dir/../proj_other/ext.py"])
def test_file_resource_denies_paths_leaving_root(project, path):
    with pytest.raises(ValueError, match="Access denied"):
        FileService(_ctx(project)).get_file_content(path)


def test_file_resource_denies_parent_of_self_link(project, tmp_path):
    (tmp_path / "sibling.txt").write_text("MARKER outside\n")
    _symlink(".", project / "self")
    with pytest.raises(ValueError, match="Access denied"):
        FileService(_ctx(project)).get_file_content("self/../sibling.txt")


@pytest.mark.skipif(not hasattr(os, "pathconf"), reason="needs PATH_MAX")
@pytest.mark.parametrize("tail", ["exit/sibling.txt", "exit/../{parent}/sibling.txt"])
def test_file_resource_denies_link_too_deep_to_resolve(project, tmp_path, monkeypatch, tail):
    # realpath stops following links once the resolved path exceeds PATH_MAX; open() does not.
    (tmp_path / "sibling.txt").write_text("MARKER outside\n")
    segment = "d" * 200
    depth = os.pathconf(project, "PC_PATH_MAX") // len(segment) + 1
    monkeypatch.chdir(project)
    for _ in range(depth):
        os.mkdir(segment)
        _symlink(segment, "s")
        os.chdir("s")
    _symlink(tmp_path, "exit")
    path = "s/" * depth + tail.format(parent=tmp_path.name)
    assert (project / path).read_text() == "MARKER outside\n"
    with pytest.raises(ValueError, match="Access denied"):
        FileService(_ctx(project)).get_file_content(path)


def test_file_resource_reads_through_symlinked_root(project, tmp_path):
    _symlink(project, tmp_path / "root_link")
    assert FileService(_ctx(tmp_path / "root_link")).get_file_content("alias.py") == INSIDE


# --- indexes ---------------------------------------------------------------


INDEXED = {"main.py", "pkg/mod.py", "alias.py"}


@pytest.mark.parametrize("parallel", [True, False])
def test_json_index_contains_only_files_inside_root(project, parallel):
    index = JSONIndexBuilder(str(project)).build_index(parallel=parallel)
    assert set(index["files"]) == INDEXED
    assert "outside_fn" not in json.dumps(index)


@pytest.mark.parametrize("parallel", [True, False])
def test_sqlite_index_contains_only_files_inside_root(project, parallel):
    manager = SQLiteIndexManager()
    assert manager.set_project_path(str(project))
    manager.index_builder.build_index(parallel=parallel)
    with manager.store.connect() as conn:
        paths = {row["path"] for row in conn.execute("SELECT path FROM files")}
        symbols = {row["short_name"] for row in conn.execute("SELECT short_name FROM symbols")}
    assert paths == INDEXED
    assert symbols == {"inside_fn"}


def test_shallow_index_omits_files_outside_root(project):
    manager = ShallowIndexManager()
    assert manager.set_project_path(str(project))
    assert manager.build_index()
    files = manager.get_file_list()
    assert INDEXED <= set(files)
    assert "escape.py" not in files


def test_index_of_symlinked_root_is_complete(project, tmp_path):
    _symlink(project, tmp_path / "root_link")
    index = JSONIndexBuilder(str(tmp_path / "root_link")).build_index()
    assert set(index["files"]) == INDEXED


def test_index_keeps_in_root_link_spelled_in_other_case(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    (project / "main.py").write_text(INSIDE)
    other_case = tmp_path / "PROJ"
    if not other_case.exists():
        pytest.skip("file system is case-sensitive")
    _symlink(other_case / "main.py", project / "alias.py")
    index = JSONIndexBuilder(str(project)).build_index()
    assert set(index["files"]) == {"main.py", "alias.py"}


def test_walk_that_descends_into_links_stays_inside_root(tmp_path, outside, monkeypatch):
    # os.walk descends into Windows junctions the way followlinks=True does for symlinks.
    project = tmp_path / "proj"
    project.mkdir()
    (project / "main.py").write_text(INSIDE)
    _symlink(outside, project / "escape_dir")
    monkeypatch.setattr(os, "walk", functools.partial(os.walk, followlinks=True))
    assert set(JSONIndexBuilder(str(project)).build_index()["files"]) == {"main.py"}
    assert set(BasicSearchStrategy().search("MARKER", str(project))) == {"main.py"}


# --- get_symbol_body ---------------------------------------------------------


@pytest.fixture(name="symbol_service")
def _symbol_service(project, monkeypatch):
    manager = SQLiteIndexManager()
    assert manager.set_project_path(str(project))
    assert manager.build_index()
    monkeypatch.setattr(code_intelligence_service, "get_index_manager", lambda: manager)
    return CodeIntelligenceService(_ctx(project))


@pytest.mark.parametrize("path", ["main.py", "alias.py"])
def test_symbol_body_reads_files_inside_root(symbol_service, path):
    result = symbol_service.get_symbol_body(path, "inside_fn")
    assert result["status"] == "success"
    assert "MARKER inside" in result["code"]


def test_symbol_body_denies_file_listed_by_stale_index(symbol_service, project, outside):
    # The saved index lists main.py; the file now leads outside the root.
    (project / "main.py").unlink()
    _symlink(outside / "ext.py", project / "main.py")
    with pytest.raises(ValueError, match="Access denied"):
        symbol_service.get_symbol_body("main.py", "inside_fn")


# --- search --------------------------------------------------------------


def _search_files(project, strategy):
    response = SearchService(_ctx(project, strategy)).search_code("MARKER", max_results=None)
    assert "MARKER outside" not in json.dumps(response)
    return {os.path.normpath(match["file"]).replace(os.sep, "/") for match in response["results"]}


def test_basic_search_reads_only_files_inside_root(project):
    assert _search_files(project, BasicSearchStrategy()) == INDEXED


def test_basic_search_ignores_gitignore_outside_root(project, outside):
    (outside / "rules").write_text("main.py\n")
    _symlink(outside / "rules", project / ".gitignore")
    assert _search_files(project, BasicSearchStrategy()) == INDEXED


def test_basic_search_applies_gitignore_linked_inside_root(project):
    (project / "rules").write_text("main.py\n")
    _symlink("rules", project / ".gitignore")
    assert _search_files(project, BasicSearchStrategy()) == INDEXED - {"main.py"}


def test_basic_search_survives_gitignore_linked_to_directory(project):
    _symlink("pkg", project / ".gitignore")
    assert _search_files(project, BasicSearchStrategy()) == INDEXED


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_git_grep_omits_tracked_directory_replaced_by_link(project, outside):
    (project / "pkg" / "ext.py").write_text(INSIDE)
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    subprocess.run(["git", "add", "-A"], cwd=project, check=True)
    shutil.rmtree(project / "pkg")
    _symlink(outside, project / "pkg")
    assert _search_files(project, GrepStrategy()) == {"main.py"}


needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
posix_names = pytest.mark.skipif(os.name == "nt", reason="names are not valid on Windows")


def _git_project(tmp_path, files, config=()):
    """Create a git repository tracking files, given as {relative path: bytes}."""
    project = tmp_path / "repo"
    for name, content in files.items():
        path = os.path.join(os.fsencode(project), os.fsencode(name))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(content)
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    for key, value in config:
        subprocess.run(["git", "config", key, value], cwd=project, check=True)
    subprocess.run(["git", "add", "-A"], cwd=project, check=True)
    return project


def _grep(project, **options):
    response = SearchService(_ctx(project, GrepStrategy())).search_code(
        "MARKER", max_results=None, **options
    )
    json.dumps(response, ensure_ascii=False).encode("utf-8")
    assert response["pagination"]["total_matches"] == len(response["results"])
    return [(match["file"], match["line"], match["text"]) for match in response["results"]]


# The reviewer-reported names, then names that imitate other parts of the output.
REPLACED_DIRECTORIES = [
    "pkg", "資料", 'q"x', "d:1:x", "release-2024-q1", "a\\b", "x\ny", "--\nfoo",
]


@needs_git
@posix_names
@pytest.mark.parametrize("context_lines", [0, 1])
@pytest.mark.parametrize("config", [(), (("color.ui", "always"),), (("grep.column", "true"),)])
@pytest.mark.parametrize("name", REPLACED_DIRECTORIES)
def test_git_grep_omits_replaced_directory_with_any_name(tmp_path, name, config, context_lines):
    project = _git_project(
        tmp_path, {"in.py": b"MARKER in\n", f"{name}/s.py": b"MARKER tracked\n"}, config
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "s.py").write_bytes(b"before OUTSIDE\nMARKER OUTSIDE\rx:5:MARKER OUTSIDE\nafter\n")
    shutil.rmtree(project / name)
    _symlink(outside, project / name)
    assert _grep(project, context_lines=context_lines) == [("in.py", 1, "MARKER in")]


@needs_git
@posix_names
def test_git_grep_omits_name_that_may_be_a_separator_and_a_replaced_directory(tmp_path):
    # "--\nfoo/s.py" is either that file, or a group separator followed by "foo/s.py".
    project = _git_project(
        tmp_path,
        {"a.py": b"MARKER a\n", "foo/s.py": b"MARKER foo\n", "--\nfoo/s.py": b"MARKER odd\n"},
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "s.py").write_bytes(b"MARKER OUTSIDE\n")
    shutil.rmtree(project / "foo")
    _symlink(outside, project / "foo")
    assert "OUTSIDE" not in str(_grep(project, context_lines=1))


@needs_git
@pytest.mark.parametrize("config", [(), (("color.ui", "always"),), (("grep.column", "true"),)])
def test_git_grep_returns_ordinary_files_with_their_real_names(tmp_path, config):
    project = _git_project(
        tmp_path,
        {
            "資料/說明.py": b"MARKER one\r\n",
            "release-2024-q1/a.py": b"x: y: z\nMARKER two: b: c\nlast\n",
            "main.py": b"1\n2\n3\nMARKER three",
        },
        config,
    )
    assert _grep(project) == [
        ("main.py", 4, "MARKER three"),
        ("release-2024-q1/a.py", 2, "MARKER two: b: c"),
        ("資料/說明.py", 1, "MARKER one"),
    ]
    assert _grep(project, context_lines=1) == [
        ("main.py", 3, "3"),
        ("main.py", 4, "MARKER three"),
        ("release-2024-q1/a.py", 1, "x: y: z"),
        ("release-2024-q1/a.py", 2, "MARKER two: b: c"),
        ("release-2024-q1/a.py", 3, "last"),
        ("資料/說明.py", 1, "MARKER one"),
    ]


@needs_git
@pytest.mark.parametrize("context_lines", [0, 1])
def test_git_grep_survives_binary_notices_and_odd_bytes(tmp_path, context_lines):
    project = _git_project(
        tmp_path,
        {
            ".gitattributes": b"text.dat diff\n",
            "a.bin": b"MARKER \0 binary\n",
            "b-1-c.bin": b"MARKER \0 binary\n",
            "main.py": b"MARKER \xff\xfe\n",
            "text.dat": b"MARKER \0 nul\n",
            "z.bin": b"MARKER \0 binary\n",
        },
    )
    assert _grep(project, context_lines=context_lines) == [
        ("main.py", 1, "MARKER \ufffd\ufffd"),
        ("text.dat", 1, "MARKER \0 nul"),
    ]


@needs_git
@posix_names
def test_git_grep_handles_file_names_that_are_not_utf8(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "s.py").write_bytes(b"MARKER OUTSIDE\n")
    replaced = os.fsdecode(b"bad\xff")
    try:
        project = _git_project(
            tmp_path,
            {f"{replaced}/s.py": b"MARKER tracked\n", os.fsdecode(b"ok\xff.py"): b"MARKER in\n"},
        )
    except OSError:
        pytest.skip("file system only accepts UTF-8 names")
    shutil.rmtree(project / replaced)
    _symlink(outside, project / replaced)
    assert [match[1:] for match in _grep(project)] == [(1, "MARKER in")]


def _grep_follows_links_on_request():
    if shutil.which("grep") is None:
        return False
    version = subprocess.run(["grep", "--version"], capture_output=True, check=False)
    return b"BSD" in version.stdout


@pytest.mark.skipif(not _grep_follows_links_on_request(), reason="needs BSD grep")
@pytest.mark.parametrize("context_lines", [0, 1])
def test_grep_omits_links_followed_by_user_options(tmp_path, monkeypatch, context_lines):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "s.py").write_bytes(b"before OUTSIDE\nMARKER OUTSIDE\rx:5:MARKER OUTSIDE\nafter\n")
    project = tmp_path / "proj"
    project.mkdir()
    (project / "in.py").write_bytes(b"MARKER in\n")
    for name in REPLACED_DIRECTORIES:
        _symlink(outside, project / name)
        _symlink(outside / "s.py", project / f"{name.replace('/', '')}.py")
    monkeypatch.setenv("GREP_OPTIONS", "-S")
    assert _grep(project, context_lines=context_lines) == [("./in.py", 1, "MARKER in")]


def test_search_output_omits_files_outside_root(project):
    output = "./escape.py:2:MARKER outside\n./alias.py:2:MARKER inside\n./escape.py-3-context\n"
    assert parse_search_output(output, str(project)) == {"./alias.py": [(2, "MARKER inside")]}


@pytest.mark.skipif(os.name == "nt", reason="backslash is a path separator")
def test_search_output_checks_path_as_reported_by_tool(project, outside):
    _symlink(outside / "ext.py", project / "a\\b.py")
    assert not parse_search_output("./a\\b.py:2:MARKER outside\n", str(project))


@pytest.mark.parametrize(
    ("strategy", "flag"),
    [(RipgrepStrategy(), "--no-follow"), (UgrepStrategy(), "--no-dereference")],
)
def test_config_files_cannot_make_search_tools_follow_links(project, monkeypatch, strategy, flag):
    commands = []

    def fake_run(cmd, **_kwargs):
        commands.append(cmd)
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(type(strategy), "is_available", lambda self: True)
    strategy.search("MARKER", str(project))
    options = commands[0][: commands[0].index("--")]
    assert flag in options
