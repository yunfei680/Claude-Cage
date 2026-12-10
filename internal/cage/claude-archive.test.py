import contextlib
import fcntl
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock


SOURCE = Path(__file__).resolve().with_name("claude-archive.py")
KEY = "-work-parser"
FIRST = "11111111-1111-4111-8111-111111111111"
SECOND = "22222222-2222-4222-8222-222222222222"
ACCOUNT, NEW_ACCOUNT = "a" * 24, "b" * 24


def record(**fields):
    return json.dumps(fields, ensure_ascii=False) + "\n"


def turn(session, prompt, reply, stamp="2026-01-02T03:04:05Z"):
    return (record(type="user", sessionId=session, cwd="/work/parser", timestamp=stamp,
                   message={"role": "user", "content": prompt})
            + record(type="assistant", sessionId=session, timestamp=stamp,
                     message={"role": "assistant", "content": [
                         {"type": "text", "text": reply},
                         {"type": "tool_use", "name": "Bash", "input": {"command": "ls", "description": "List files"}}]}))


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.home = self.base / "home"
        self.home.mkdir()
        environment = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("CLAUDE_CONFIG_DIR", "CLAUDE_ARCHIVE_DIR"):
            os.environ.pop(name, None)
        loader = importlib.machinery.SourceFileLoader("claude_archive", str(SOURCE))
        self.tool = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(self.tool)
        # Cage: the managed hooks are installed and the download folder is a host share.
        self.downloads = self.base / "downloads"
        self.downloads.mkdir()
        self.tool.DOWNLOADS_CONFIG = self.base / "desktop-downloads.json"
        self.tool.DOWNLOADS_CONFIG.write_text(json.dumps({"workspace": str(self.downloads)}))
        self.tool.MANAGED_HOOKS = self.base / "50-claude-archive.json"
        self.tool.MANAGED_HOOKS.write_text("{}")
        self.tool.MOUNTS = self.base / "mounts"
        self.archive = self.downloads / "claude-archive"
        self.shared = self.home / ".claude"
        self.account = self.home / ".local/share/workbench/claude-accounts" / ACCOUNT / "config"

    def put(self, path, content):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def run_tool(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = self.tool.main(list(args))
        return code, output.getvalue()

    def populate(self):
        first = self.put(self.shared / "projects" / KEY / f"{FIRST}.jsonl",
                         record(type="custom-title", customTitle="Fix the parser")
                         + turn(FIRST, "Why does it fail?<system-reminder>private reminder</system-reminder>", "The lexer drops quotes."))
        second = self.put(self.account / "projects" / KEY / f"{SECOND}.jsonl",
                          turn(SECOND, "Add a test", "Added parser_test.py."))
        self.put(self.account / "projects" / KEY / SECOND / "tool-results" / "out.txt", "tool output")
        memory = self.shared / "projects" / KEY / "memory"
        self.put(memory / "MEMORY.md", "- [Style](style.md) — tabs, not spaces\n")
        self.put(memory / "style.md", "Use tabs.\n")
        self.put(self.shared / "CLAUDE.md", "Answer in Chinese.\n")
        for config in (self.shared, self.account):
            self.put(config / ".credentials.json", '{"token": "secret"}')
        return first, second

    def test_save_archives_every_account_into_the_download_folder(self):
        first, second = self.populate()
        code, output = self.run_tool("save")
        self.assertEqual(code, 0, output)
        transcripts = self.archive / "transcripts" / KEY
        self.assertEqual((transcripts / first.name).read_bytes(), first.read_bytes())
        self.assertEqual((transcripts / second.name).read_bytes(), second.read_bytes())
        self.assertEqual((transcripts / SECOND / "tool-results/out.txt").read_text(), "tool output")
        self.assertEqual((self.archive / "memory" / KEY / "style.md").read_text(), "Use tabs.\n")
        self.assertEqual((self.archive / "memory/_global/CLAUDE.md").read_text(), "Answer in Chinese.\n")
        self.assertEqual([path for path in self.archive.rglob("*credentials*")], [])
        readable = [path for path in (self.archive / "conversations").rglob("*.md")
                    if path.name.endswith(f"Fix the parser [{FIRST[:8]}].md")]
        self.assertEqual(len(readable), 1)
        text = readable[0].read_text(encoding="utf-8")
        self.assertIn("Why does it fail?", text)
        self.assertIn("The lexer drops quotes.", text)
        self.assertNotIn("private reminder", text)
        self.assertIn("Use tabs.", (self.archive / self.tool.PACK).read_text(encoding="utf-8"))

        code, output = self.run_tool("save")
        self.assertIn("复制/追加 0 个文件", output)
        with first.open("a", encoding="utf-8") as stream:
            stream.write(turn(FIRST, "And unicode?", "已修复。", "2026-01-02T04:00:00Z"))
        code, output = self.run_tool("save")
        self.assertIn("复制/追加 1 个文件", output)
        self.assertEqual((transcripts / first.name).read_bytes(), first.read_bytes())
        self.assertIn("已修复。", readable[0].read_text(encoding="utf-8"))

    def test_rewritten_transcript_keeps_the_archived_copy_aside(self):
        first, _ = self.populate()
        self.run_tool("save")
        archived = first.read_bytes()
        first.write_text(turn(FIRST, "Different start", "Different answer"), encoding="utf-8")
        self.run_tool("save")
        copy = self.archive / "transcripts" / KEY / first.name
        self.assertEqual(copy.read_bytes(), first.read_bytes())
        aside = list(copy.parent.glob(first.name + ".replaced-*"))
        self.assertEqual([path.read_bytes() for path in aside], [archived])

    def test_missing_chosen_folder_is_not_created(self):
        self.populate()
        chosen = self.base / "share" / "archive"
        chosen.parent.mkdir()
        self.assertEqual(self.run_tool("config", "--dir", str(chosen))[0], 0)
        chosen.rmdir()
        code, output = self.run_tool("save")
        self.assertEqual(code, 2)
        self.assertFalse(chosen.exists())
        self.run_tool("config", "--default-dir")
        self.assertEqual(self.run_tool("save")[0], 0)
        self.assertTrue((self.archive / "manifest.json").is_file())

    def test_restore_adds_only_what_the_new_account_is_missing(self):
        self.populate()
        self.run_tool("save")
        # A new VM: the old history is gone and the shared memory has a newer note.
        for config in (self.shared / "projects", self.account.parent.parent):
            for path in sorted(config.rglob("*"), reverse=True):
                path.unlink() if path.is_file() else path.rmdir()
        memory = self.shared / "projects" / KEY / "memory"
        self.put(memory / "MEMORY.md", "- [Style](style.md) — tabs, not spaces\n")
        self.put(memory / "style.md", "Use spaces now.\n")
        target = self.home / ".local/share/workbench/claude-accounts" / NEW_ACCOUNT / "config"
        target.mkdir(parents=True)

        code, output = self.run_tool("restore", "--account", "bbb", "--dry-run")
        self.assertEqual(code, 0, output)
        self.assertFalse((target / "projects").exists())

        code, output = self.run_tool("restore", "--account", "bbb")
        self.assertEqual(code, 0, output)
        restored = target / "projects" / KEY
        self.assertEqual({path.name for path in restored.glob("*.jsonl")}, {f"{FIRST}.jsonl", f"{SECOND}.jsonl"})
        self.assertEqual((restored / SECOND / "tool-results/out.txt").read_text(), "tool output")
        self.assertEqual((memory / "style.md").read_text(), "Use spaces now.\n")
        aside = list(memory.glob("style-restored-*.md"))
        self.assertEqual([path.read_text() for path in aside], ["Use tabs.\n"])
        index = (memory / "MEMORY.md").read_text(encoding="utf-8")
        self.assertIn(aside[0].name, index)
        self.assertEqual(index.count("tabs, not spaces"), 1)
        self.assertFalse((target / ".credentials.json").exists())

        before = {path: path.read_bytes() for path in self.home.rglob("*") if path.is_file()}
        code, output = self.run_tool("restore", "--account", "bbb")
        self.assertEqual(code, 0, output)
        self.assertEqual({path: path.read_bytes() for path in self.home.rglob("*") if path.is_file()}, before)

    def test_removed_memory_note_is_kept_aside_and_not_restored(self):
        self.populate()
        self.run_tool("save")
        memory = self.shared / "projects" / KEY / "memory"
        (memory / "style.md").unlink()
        (memory / "MEMORY.md").write_text("", encoding="utf-8")
        self.run_tool("save")
        self.assertFalse((self.archive / "memory" / KEY / "style.md").exists())
        self.assertTrue((self.archive / "memory-removed" / KEY / "style.md").is_file())
        self.run_tool("restore")
        self.assertFalse((memory / "style.md").exists())

    def test_hook_archives_in_the_background_unless_turned_off(self):
        self.populate()
        chosen = self.base / "chosen"
        self.run_tool("config", "--dir", str(chosen))
        started = time.monotonic()
        self.assertEqual(self.run_tool("hook")[0], 0)
        self.assertLess(time.monotonic() - started, 5)
        deadline = time.monotonic() + 60
        while not (chosen / "manifest.json").is_file() and time.monotonic() < deadline:
            time.sleep(0.1)
        # The background run holds the lock until it has finished writing.
        with open(self.tool.STATE_DIR / "lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
        self.assertTrue((chosen / "transcripts" / KEY / f"{FIRST}.jsonl").is_file())

        self.run_tool("config", "--off")
        with mock.patch.object(self.tool.subprocess, "Popen", side_effect=AssertionError("archive started")):
            self.assertEqual(self.run_tool("hook")[0], 0)
        self.run_tool("config", "--on")
        self.assertNotIn("enabled", json.loads(self.tool.CONFIG_FILE.read_text()))

    def test_status_finds_hooks_left_by_a_separate_install(self):
        self.populate()
        settings = self.put(self.shared / "settings.json", json.dumps({
            "model": "opus",
            "hooks": {"Stop": [{"hooks": [{"type": "command", "command": self.tool.HOOK_COMMAND}]}],
                      "PreToolUse": [{"hooks": [{"type": "command", "command": "lint"}]}]}}))
        output = self.run_tool("status")[1]
        self.assertIn("claude-archive uninstall", output)
        self.assertIn(str(settings), output)
        self.run_tool("uninstall")
        self.assertEqual(json.loads(settings.read_text()), {
            "model": "opus", "hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "lint"}]}]}})
        self.assertNotIn("claude-archive uninstall", self.run_tool("status")[1])

    def test_windows_path_of_a_folder_shared_from_the_host(self):
        self.tool.MOUNTS.write_text(
            "/dev/vda1 / ext4 rw 0 0\n"
            ":C:/Users/Jae\\040Young/.claude-cage-downloads /c/Users/Jae\\040Young/.claude-cage-downloads fuse.sshfs rw 0 0\n"
            ":F:/claude\\040cage /f/claude\\040cage fuse.sshfs rw 0 0\n")
        self.assertEqual(self.tool.host_path("/c/Users/Jae Young/.claude-cage-downloads/claude-archive"),
                         "C:\\Users\\Jae Young\\.claude-cage-downloads\\claude-archive")
        self.assertEqual(self.tool.host_path("/f/claude cage"), "F:\\claude cage")
        self.assertIsNone(self.tool.host_path("/f/claude cage2"))
        self.assertIsNone(self.tool.host_path(self.home))


if __name__ == "__main__":
    unittest.main()
