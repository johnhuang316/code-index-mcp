"""Git grep fallback must search the working tree, including new source files."""
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from code_index_mcp.search.grep import GrepStrategy
from code_index_mcp.services.search_service import SearchService


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_git_grep_includes_untracked_but_not_ignored_files(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    (tmp_path / "tracked.py").write_text("WORKTREE_MARKER\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", ".gitignore", "tracked.py"], cwd=tmp_path, check=True
    )
    (tmp_path / "new.py").write_text("WORKTREE_MARKER\n", encoding="utf-8")
    (tmp_path / "ignored.py").write_text("WORKTREE_MARKER\n", encoding="utf-8")
    settings = SimpleNamespace(
        get_preferred_search_tool=lambda: GrepStrategy(), load_config=lambda: {}
    )
    ctx = SimpleNamespace(request_context=SimpleNamespace(
        lifespan_context=SimpleNamespace(base_path=str(tmp_path), settings=settings)
    ))

    result = SearchService(ctx).search_code("WORKTREE_MARKER", file_pattern="*.py")
    assert result["pagination"]["total_matches"] == 2
    assert {match["file"] for match in result["results"]} == {"tracked.py", "new.py"}
