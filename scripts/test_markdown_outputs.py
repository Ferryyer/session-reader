"""Publication and source-isolation tests for the two Markdown commands."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

try:
    from . import remove_defensive, render_markdown
except ImportError:
    import remove_defensive
    import render_markdown


class MarkdownOutputTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "events.jsonl"
        self.source.write_text("", encoding="utf-8")
        self.edits = self.root / "edits.jsonl"
        self.edits.write_text("", encoding="utf-8")
        self.output = self.root / "out" / "review.md"

    def test_an_existing_partial_is_not_removed(self):
        self.output.parent.mkdir()
        pending = self.output.with_name("review.md.partial")
        pending.write_text("in progress", encoding="utf-8")
        remove_defensive.render_cleaned(self.source, self.output, [])
        self.assertEqual(pending.read_text(encoding="utf-8"), "in progress")
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)

    def test_other_writer_finishing_during_render_keeps_its_output(self):
        def another_writer(*args, **kwargs):
            yield "title"
            self.output.write_text("other result", encoding="utf-8")
            yield "body"

        with (
            patch.object(render_markdown, "iter_render", another_writer),
            self.assertRaises(FileExistsError),
        ):
            remove_defensive.render_cleaned(self.source, self.output, [])
        self.assertEqual(self.output.read_text(encoding="utf-8"), "other result")
        self.assertEqual(list(self.output.parent.iterdir()), [self.output])

    def test_both_commands_reject_every_source_root_before_creating_directories(self):
        for key in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "PASEO_HOME"):
            for command, extra in (
                (render_markdown, []),
                (remove_defensive, [self.edits]),
            ):
                with self.subTest(key=key, command=command.__name__):
                    home = self.root / key
                    result = subprocess.run(
                        [
                            sys.executable,
                            command.__file__,
                            self.source,
                            *extra,
                            home / "out" / "new.md",
                        ],
                        env={**os.environ, key: str(home)},
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("outside", json.loads(result.stderr)["error"])
                    self.assertFalse(home.exists())

    def test_linked_directory_resolving_into_source_is_rejected(self):
        home = self.root / "protected"
        home.mkdir()
        alias = self.root / "alias"
        try:
            alias.symlink_to(home, target_is_directory=True)
        except OSError:
            self.skipTest("Directory symlinks unavailable")
        with (
            patch.dict(os.environ, CODEX_HOME=str(home)),
            self.assertRaises(ValueError),
        ):
            remove_defensive.render_cleaned(self.source, alias / "out.md", [])
        self.assertFalse(list(home.iterdir()))

    def test_invalid_input_leaves_no_export_or_staging_file(self):
        self.source.write_text("invalid JSON\n", encoding="utf-8")
        result = subprocess.run(
            [sys.executable, render_markdown.__file__, self.source, self.output],
            capture_output=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertFalse(self.output.exists())
        self.assertFalse(list(self.output.parent.glob("*.partial")))
