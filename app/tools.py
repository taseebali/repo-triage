"""Tool implementations the agent can call: list_files, search_code, read_file.

All tools are sandboxed to the cloned repo's directory — every model-supplied
path is resolved and verified to stay inside it before anything is read.
The docstrings double as the tool descriptions sent to Claude (see TOOL_DEFINITIONS).
"""

import shutil
import subprocess
from pathlib import Path

MAX_LIST_ENTRIES = 300
MAX_LIST_SCAN = 2000  # upper bound on directory entries walked, before paging
MAX_SEARCH_MATCHES = 60
MAX_READ_LINES = 400


class ToolError(Exception):
    """Raised for invalid tool input (bad path, traversal attempt, etc.)."""


class RepoTools:
    """Tools bound to one cloned repository."""

    def __init__(self, repo_root: str):
        self.root = Path(repo_root).resolve()
        if not self.root.is_dir():
            raise ToolError(f"repo root does not exist: {repo_root}")

    def _resolve(self, path: str) -> Path:
        """Resolve a model-supplied path and enforce the sandbox boundary."""
        candidate = (self.root / path).resolve()
        if candidate != self.root and self.root not in candidate.parents:
            raise ToolError(f"path escapes the repository: {path!r}")
        return candidate

    def list_files(self, path: str = ".", max_depth: int = 2, offset: int = 0) -> list[str]:
        """List files and directories under a path in the repository.

        Directories are suffixed with '/'. Depth is limited to avoid dumping
        huge trees; drill into subdirectories with further calls. If the
        result is truncated, call again with offset=<count so far> to page
        through the rest.
        """
        base = self._resolve(path)
        if not base.is_dir():
            raise ToolError(f"not a directory: {path!r}")
        max_depth = max(1, min(int(max_depth), 5))
        offset = max(0, int(offset))

        all_entries: list[str] = []

        def walk(d: Path, depth: int) -> None:
            if len(all_entries) >= MAX_LIST_SCAN:
                return
            for child in sorted(d.iterdir(), key=lambda p: (p.is_file(), p.name.lower())):
                if child.name == ".git":
                    continue
                if len(all_entries) >= MAX_LIST_SCAN:
                    return
                rel = child.relative_to(self.root).as_posix()
                if child.is_dir():
                    all_entries.append(rel + "/")
                    if depth < max_depth:
                        walk(child, depth + 1)
                else:
                    all_entries.append(rel)

        walk(base, 1)
        page = all_entries[offset : offset + MAX_LIST_ENTRIES]
        remaining = len(all_entries) - offset - len(page)
        if remaining > 0:
            page.append(
                f"... ({remaining} more; call again with offset={offset + len(page)})"
            )
        return page

    def search_code(self, query: str, file_glob: str = "*") -> list[dict]:
        """Search the repository for a regex pattern using ripgrep.

        Returns matches with file path, line number, and the matching line.
        Use file_glob (e.g. '*.py') to narrow the search.
        """
        if not query.strip():
            raise ToolError("query must be non-empty")
        rg = shutil.which("rg")
        if rg is None:
            raise ToolError("ripgrep (rg) is not installed on this host")

        cmd = [
            rg, "--no-heading", "--line-number", "--color", "never",
            "--max-columns", "300", "--glob", file_glob, "--glob", "!.git",
            "-e", query, ".",
        ]
        result = subprocess.run(
            cmd, cwd=self.root, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
        if result.returncode == 1:  # rg: no matches
            return []
        if result.returncode not in (0, 1):
            raise ToolError(f"ripgrep error: {result.stderr.strip()[:500]}")

        matches: list[dict] = []
        for line in result.stdout.splitlines():
            # rg output: <path>:<line>:<text>  (use maxsplit; text may contain ':')
            parts = line.split(":", 2)
            if len(parts) != 3 or not parts[1].isdigit():
                continue
            matches.append(
                {
                    "file": Path(parts[0]).as_posix(),
                    "line": int(parts[1]),
                    "text": parts[2].strip(),
                }
            )
            if len(matches) >= MAX_SEARCH_MATCHES:
                matches.append({"note": "results truncated; refine your query"})
                break
        return matches

    def read_file(self, path: str, start_line: int = 1, end_line: int = 200) -> str:
        """Read a bounded slice of a file (1-indexed, inclusive), never a whole repo.

        At most 400 lines per call. The output is footed with the file's
        total line count and whether this slice reached EOF, so you know
        whether to page further with a new start_line.
        """
        target = self._resolve(path)
        if not target.is_file():
            raise ToolError(f"not a file: {path!r}")
        start_line = max(1, int(start_line))
        end_line = max(start_line, int(end_line))
        if end_line - start_line + 1 > MAX_READ_LINES:
            end_line = start_line + MAX_READ_LINES - 1

        out: list[str] = []
        total_lines = 0
        with open(target, "r", encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f, start=1):
                total_lines = i
                if start_line <= i <= end_line:
                    out.append(f"{i}\t{line.rstrip(chr(10))}")

        body = "\n".join(out) if out else f"(no content in lines {start_line}-{end_line})"
        if total_lines <= end_line:
            footer = f"--- end of file (total {total_lines} lines) ---"
        else:
            footer = (
                f"--- showing lines {start_line}-{end_line} of {total_lines} total; "
                f"call again with start_line={end_line + 1} to continue ---"
            )
        return f"{body}\n{footer}"


# Tool definitions sent to Claude via the Messages API `tools` parameter.
TOOL_DEFINITIONS = [
    {
        "name": "list_files",
        "description": RepoTools.list_files.__doc__.strip(),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Directory path relative to the repo root. Default '.'",
                },
                "max_depth": {
                    "type": "integer",
                    "description": "How many directory levels to descend (1-5). Default 2.",
                },
                "offset": {
                    "type": "integer",
                    "description": "Skip this many entries (for paging past a truncated listing). Default 0.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "search_code",
        "description": RepoTools.search_code.__doc__.strip(),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Regex pattern to search for (ripgrep syntax).",
                },
                "file_glob": {
                    "type": "string",
                    "description": "Glob to restrict files searched, e.g. '*.py'. Default '*'.",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "read_file",
        "description": RepoTools.read_file.__doc__.strip(),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "File path relative to the repo root.",
                },
                "start_line": {"type": "integer", "description": "First line, 1-indexed. Default 1."},
                "end_line": {"type": "integer", "description": "Last line, inclusive. Default 200."},
            },
            "required": ["path"],
        },
    },
]
