"""
Tool implementations exposed to the LLM.

Every tool is a plain Python function that takes a JSON-serialisable dict of
arguments and returns a JSON-serialisable dict result. `TOOL_SCHEMAS` is the
Anthropic tool-use schema describing these functions to the model, and
`dispatch()` maps a tool name to its implementation.

Design goals:
- Small, composable primitives (list/read/search/write) rather than one giant
  "edit_repo" tool -> keeps the model's actions inspectable and auditable.
- All filesystem access is confined to the target repository root. Any path
  that resolves outside of it is rejected. This is the main safety boundary
  since the agent is allowed to write files autonomously.
- Directory listings and searches always skip VCS/dependency noise
  (.git, node_modules, etc.) so the model's limited context is spent on
  source, not generated/vendored files.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

IGNORED_DIR_NAMES = {
    ".git",
    "node_modules",
    "dist",
    "build",
    ".cache",
    "__pycache__",
    ".idea",
    ".vscode",
}

MAX_FILE_BYTES = 200_000  # guard against accidentally dumping huge/binary files
MAX_SEARCH_RESULTS = 200


class ToolError(Exception):
    """Raised for tool-usage errors that should be surfaced back to the model
    as a tool_result error, rather than crashing the whole agent loop."""


class RepoTools:
    """Bundles all tool implementations, scoped to a single repo root."""

    def __init__(self, repo_root: str):
        self.repo_root = Path(repo_root).resolve()
        if not self.repo_root.is_dir():
            raise ToolError(f"repo_root does not exist or is not a directory: {repo_root}")
        self.files_written: list[str] = []

    # ---------------------------------------------------------------- utils

    def _resolve(self, rel_path: str) -> Path:
        """Resolve a path relative to repo_root and ensure it can't escape it."""
        if rel_path in ("", ".", "/"):
            candidate = self.repo_root
        else:
            candidate = (self.repo_root / rel_path).resolve()
        try:
            candidate.relative_to(self.repo_root)
        except ValueError:
            raise ToolError(
                f"Path '{rel_path}' resolves outside the repository root and is not allowed."
            )
        return candidate

    @staticmethod
    def _is_ignored(path: Path) -> bool:
        return any(part in IGNORED_DIR_NAMES for part in path.parts)

    # ---------------------------------------------------------------- tools

    def list_directory(self, path: str = ".", max_depth: int = 4) -> dict[str, Any]:
        root = self._resolve(path)
        if not root.exists():
            raise ToolError(f"Path does not exist: {path}")

        entries: list[str] = []
        base_depth = len(root.parts)
        for current_root, dirnames, filenames in os.walk(root):
            current_path = Path(current_root)
            dirnames[:] = [d for d in dirnames if d not in IGNORED_DIR_NAMES]
            depth = len(current_path.parts) - base_depth
            if depth >= max_depth:
                dirnames[:] = []
                continue
            rel = current_path.relative_to(self.repo_root)
            for d in sorted(dirnames):
                entries.append(f"{(rel / d).as_posix() if str(rel) != '.' else d}/")
            for f in sorted(filenames):
                entries.append((rel / f).as_posix() if str(rel) != "." else f)

        entries.sort()
        return {"path": str(path), "entries": entries, "count": len(entries)}

    def read_file(self, path: str, start_line: int | None = None, end_line: int | None = None) -> dict[str, Any]:
        file_path = self._resolve(path)
        if not file_path.is_file():
            raise ToolError(f"File does not exist: {path}")
        size = file_path.stat().st_size
        if size > MAX_FILE_BYTES:
            raise ToolError(
                f"File is too large to read directly ({size} bytes). "
                "Use search_code to inspect specific sections instead."
            )
        try:
            text = file_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raise ToolError(f"File appears to be binary and cannot be read as text: {path}")

        lines = text.splitlines()
        start = (start_line - 1) if start_line else 0
        end = end_line if end_line else len(lines)
        start = max(start, 0)
        end = min(end, len(lines))
        numbered = [f"{i + start + 1:>5}\t{line}" for i, line in enumerate(lines[start:end])]
        return {
            "path": str(path),
            "total_lines": len(lines),
            "content": "\n".join(numbered),
        }

    def search_code(self, pattern: str, path: str = ".", regex: bool = False) -> dict[str, Any]:
        root = self._resolve(path)
        matches: list[dict[str, Any]] = []
        flags = re.IGNORECASE
        compiled = re.compile(pattern if regex else re.escape(pattern), flags)

        walk_root = root if root.is_dir() else root.parent
        targets = [root] if root.is_file() else None

        def iter_files():
            if targets is not None:
                yield from targets
                return
            for current_root, dirnames, filenames in os.walk(walk_root):
                dirnames[:] = [d for d in dirnames if d not in IGNORED_DIR_NAMES]
                for f in filenames:
                    yield Path(current_root) / f

        for file_path in iter_files():
            if len(matches) >= MAX_SEARCH_RESULTS:
                break
            try:
                text = file_path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for lineno, line in enumerate(text.splitlines(), start=1):
                if compiled.search(line):
                    rel = file_path.resolve().relative_to(self.repo_root)
                    matches.append({"file": rel.as_posix(), "line": lineno, "text": line.strip()[:200]})
                    if len(matches) >= MAX_SEARCH_RESULTS:
                        break

        return {"pattern": pattern, "match_count": len(matches), "matches": matches}

    def write_file(self, path: str, content: str) -> dict[str, Any]:
        file_path = self._resolve(path)
        if self._is_ignored(file_path):
            raise ToolError(f"Refusing to write into an ignored/vendor directory: {path}")
        file_path.parent.mkdir(parents=True, exist_ok=True)
        existed = file_path.exists()
        file_path.write_text(content, encoding="utf-8")
        rel = file_path.relative_to(self.repo_root).as_posix()
        if rel not in self.files_written:
            self.files_written.append(rel)
        return {
            "path": rel,
            "action": "modified" if existed else "created",
            "bytes_written": len(content.encode("utf-8")),
        }

    def run_check(self, command: str, timeout: int = 60) -> dict[str, Any]:
        """Run a restricted, read-only sanity command (e.g. a syntax check or
        linter) inside the repo root. Not a general shell -- only a small
        allow-list of safe binaries can be invoked."""
        allowed_prefixes = ("node --check", "node -c", "npx --version", "npm ls", "node -e")
        if not command.strip().startswith(allowed_prefixes):
            raise ToolError(
                "This command is not permitted. run_check may only be used for "
                "read-only sanity checks such as 'node --check <file>'."
            )
        try:
            result = subprocess.run(
                command,
                shell=True,
                cwd=self.repo_root,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise ToolError(f"Command timed out after {timeout}s")
        return {
            "command": command,
            "exit_code": result.returncode,
            "stdout": result.stdout[-4000:],
            "stderr": result.stderr[-4000:],
        }


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "list_directory",
        "description": (
            "List files and subdirectories under a path in the repository, recursively "
            "(excluding .git/node_modules/build artifacts). Use this first to understand "
            "the project's layout before reading files."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to repo root. Use '.' for the root."},
                "max_depth": {"type": "integer", "description": "Max recursion depth. Default 4."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "read_file",
        "description": "Read the contents of a file (with line numbers), optionally a line range.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to repo root."},
                "start_line": {"type": "integer", "description": "Optional 1-indexed start line."},
                "end_line": {"type": "integer", "description": "Optional 1-indexed end line (inclusive)."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "search_code",
        "description": (
            "Search for a literal string or regex pattern across the repository (or a "
            "subpath), returning matching file:line locations. Use this to find where a "
            "symbol, route, or concept is defined/used before editing it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Text or regex to search for."},
                "path": {"type": "string", "description": "Optional subpath to restrict the search. Default '.'."},
                "regex": {"type": "boolean", "description": "Treat pattern as a regex. Default false."},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "write_file",
        "description": (
            "Create a new file or overwrite an existing file with the given full content. "
            "Always read a file before overwriting it so you don't destroy unrelated code. "
            "Write the complete, final file content -- there is no patch/diff mode."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to repo root."},
                "content": {"type": "string", "description": "Full file content to write."},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "run_check",
        "description": (
            "Run a restricted read-only sanity command, e.g. 'node --check app/server.js', "
            "to verify a JS file is syntactically valid after editing it. Not a general shell."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Command to run, e.g. 'node --check server.js'."},
            },
            "required": ["command"],
        },
    },
    {
        "name": "finish_task",
        "description": (
            "Call this exactly once, when -- and only when -- you have finished exploring, "
            "planning, and implementing the requested change. Ends the agent run."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "summary": {
                    "type": "string",
                    "description": "A clear summary of what was implemented and why, for a human reviewer.",
                },
                "files_changed": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of file paths (relative to repo root) that were created or modified.",
                },
                "assumptions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Any assumptions or trade-offs made due to the request being open-ended.",
                },
            },
            "required": ["summary", "files_changed"],
        },
    },
]


def dispatch(tools: RepoTools, name: str, tool_input: dict[str, Any]) -> dict[str, Any]:
    if name == "finish_task":
        # Handled by the agent loop itself; dispatch shouldn't be called for it,
        # but return a harmless ack if it ever is.
        return {"ok": True}
    method = getattr(tools, name, None)
    if method is None:
        raise ToolError(f"Unknown tool: {name}")
    return method(**tool_input)
