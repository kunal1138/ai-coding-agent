import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from agent.tools import RepoTools, ToolError


@pytest.fixture
def repo(tmp_path: Path) -> RepoTools:
    (tmp_path / "app" / "models").mkdir(parents=True)
    (tmp_path / "app" / "models" / "note.model.js").write_text(
        "const mongoose = require('mongoose');\n"
        "const NoteSchema = mongoose.Schema({ title: String, content: String });\n"
        "module.exports = mongoose.model('Note', NoteSchema);\n"
    )
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "junk.js").write_text("should not be listed or searched")
    (tmp_path / ".git").mkdir()
    (tmp_path / "package.json").write_text('{"name": "demo"}')
    return RepoTools(str(tmp_path))


def test_list_directory_excludes_vendor_dirs(repo: RepoTools):
    result = repo.list_directory(".")
    joined = " ".join(result["entries"])
    assert "package.json" in joined
    assert "app/" in joined
    assert "node_modules" not in joined
    assert ".git" not in joined


def test_read_file_returns_numbered_content(repo: RepoTools):
    result = repo.read_file("app/models/note.model.js")
    assert "mongoose" in result["content"]
    assert result["total_lines"] == 3
    assert result["content"].startswith("    1\t")


def test_read_file_missing_raises(repo: RepoTools):
    with pytest.raises(ToolError):
        repo.read_file("nope.js")


def test_search_code_finds_match_and_skips_vendor(repo: RepoTools):
    result = repo.search_code("NoteSchema")
    assert result["match_count"] == 2  # defined on one line, referenced on another
    assert all(m["file"] == "app/models/note.model.js" for m in result["matches"])

    # a term only present in the ignored node_modules file should not be found
    result2 = repo.search_code("should not be listed")
    assert result2["match_count"] == 0


def test_write_file_creates_and_overwrites(repo: RepoTools):
    r1 = repo.write_file("app/routes/note.routes.js", "module.exports = () => {};\n")
    assert r1["action"] == "created"

    r2 = repo.write_file("app/routes/note.routes.js", "module.exports = () => { /* v2 */ };\n")
    assert r2["action"] == "modified"
    assert "app/routes/note.routes.js" in repo.files_written


def test_path_traversal_is_blocked(repo: RepoTools):
    with pytest.raises(ToolError):
        repo.read_file("../../etc/passwd")
    with pytest.raises(ToolError):
        repo.write_file("../escape.js", "evil")


def test_write_into_vendor_dir_is_blocked(repo: RepoTools):
    with pytest.raises(ToolError):
        repo.write_file("node_modules/evil.js", "evil")


def test_run_check_rejects_arbitrary_commands(repo: RepoTools):
    with pytest.raises(ToolError):
        repo.run_check("rm -rf /")
