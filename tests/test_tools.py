"""Unit tests for app.tools (stdlib unittest — no extra test dependency)."""

import shutil
import tempfile
import unittest
from pathlib import Path

from app.tools import RepoTools, ToolError


class RepoToolsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="tools-test-"))
        (cls.root / "src" / "pkg").mkdir(parents=True)
        (cls.root / ".git").mkdir()
        (cls.root / ".git" / "config").write_text("should never appear")
        (cls.root / "README.md").write_text("# demo\n")
        (cls.root / "src" / "pkg" / "mod.py").write_text(
            "\n".join(f"line {i}  # find_me_{i}" for i in range(1, 51)) + "\n"
        )

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def setUp(self):
        self.tools = RepoTools(str(self.root))

    # list_files -------------------------------------------------------------
    def test_list_files_default_depth(self):
        entries = self.tools.list_files()
        self.assertIn("README.md", entries)
        self.assertIn("src/", entries)
        self.assertIn("src/pkg/", entries)
        # depth 2 must not descend into src/pkg contents
        self.assertNotIn("src/pkg/mod.py", entries)

    def test_list_files_deeper(self):
        entries = self.tools.list_files(max_depth=3)
        self.assertIn("src/pkg/mod.py", entries)

    def test_list_files_skips_git_dir(self):
        entries = self.tools.list_files(max_depth=5)
        self.assertFalse(any(e.startswith(".git") for e in entries))

    def test_list_files_rejects_nondirectory(self):
        with self.assertRaises(ToolError):
            self.tools.list_files("README.md")

    def test_list_files_offset_pages_through_results(self):
        full = self.tools.list_files(max_depth=5)
        # last entry may be a "N more" note if MAX_LIST_ENTRIES was hit; this
        # repo is small so it shouldn't be, but guard against fixture growth
        self.assertFalse(full[-1].startswith("..."))
        first_two = self.tools.list_files(max_depth=5, offset=0)[:2]
        rest = self.tools.list_files(max_depth=5, offset=2)
        self.assertEqual(first_two + rest, full)

    # sandbox ----------------------------------------------------------------
    def test_path_traversal_blocked(self):
        for bad in ("..", "../..", "src/../../outside", "..\\..\\Windows"):
            with self.assertRaises(ToolError, msg=bad):
                self.tools.read_file(bad)

    def test_absolute_path_outside_blocked(self):
        with self.assertRaises(ToolError):
            self.tools.read_file("C:/Windows/win.ini")

    # read_file --------------------------------------------------------------
    def test_read_file_bounded_slice(self):
        out = self.tools.read_file("src/pkg/mod.py", start_line=5, end_line=7)
        lines = out.splitlines()
        self.assertEqual(len(lines), 4)  # 3 content lines + footer
        self.assertTrue(lines[0].startswith("5\t"))
        self.assertIn("line 7", lines[2])

    def test_read_file_reports_truncation_footer(self):
        # mod.py has 50 lines; asking for 5-7 leaves more to read
        out = self.tools.read_file("src/pkg/mod.py", start_line=5, end_line=7)
        footer = out.splitlines()[-1]
        self.assertIn("of 50 total", footer)
        self.assertIn("start_line=8", footer)

    def test_read_file_reports_eof(self):
        out = self.tools.read_file("src/pkg/mod.py", start_line=45, end_line=200)
        footer = out.splitlines()[-1]
        self.assertIn("end of file (total 50 lines)", footer)

    def test_read_file_caps_line_count(self):
        big = self.root / "big.py"
        big.write_text("\n".join(f"x = {i}" for i in range(1, 1000)) + "\n")
        try:
            out = self.tools.read_file("big.py", start_line=1, end_line=100000)
            lines = out.splitlines()
            self.assertLessEqual(len(lines) - 1, 400)  # minus footer line
            self.assertIn("start_line=401", lines[-1])
        finally:
            big.unlink()

    def test_read_file_rejects_directory(self):
        with self.assertRaises(ToolError):
            self.tools.read_file("src")

    # search_code ------------------------------------------------------------
    @unittest.skipIf(shutil.which("rg") is None, "ripgrep not installed")
    def test_search_code_finds_match(self):
        matches = self.tools.search_code("find_me_42")
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["file"], "src/pkg/mod.py")
        self.assertEqual(matches[0]["line"], 42)

    @unittest.skipIf(shutil.which("rg") is None, "ripgrep not installed")
    def test_search_code_glob_filter(self):
        self.assertEqual(self.tools.search_code("demo", file_glob="*.py"), [])
        self.assertEqual(len(self.tools.search_code("demo", file_glob="*.md")), 1)

    @unittest.skipIf(shutil.which("rg") is None, "ripgrep not installed")
    def test_search_code_no_matches_is_empty(self):
        self.assertEqual(self.tools.search_code("zz_no_such_token_zz"), [])

    def test_search_code_rejects_empty_query(self):
        with self.assertRaises(ToolError):
            self.tools.search_code("   ")


if __name__ == "__main__":
    unittest.main()
