"""Unit tests for defensive-phrasing edit validation and Markdown rendering."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

try:
    from . import remove_defensive
    from .remove_defensive import apply_edits, render_cleaned
except ImportError:
    import remove_defensive
    from remove_defensive import apply_edits, render_cleaned


class CleanupTests(unittest.TestCase):
    def event(self, text="结果 97/100。不是验收结果。", kind="assistant_output"):
        return dict(
            event_id="e1",
            kind=kind,
            data={"text": text},
            provider="codex",
            timestamp=None,
            provenance={"path": "/source/log.jsonl", "line": 1},
        )

    def test_exact_local_edit_preserves_remaining_content(self):
        e = self.event()
        result = apply_edits(e, [dict(before="不是验收结果。", after="待验收。")])
        self.assertEqual(result["data"]["text"], "结果 97/100。待验收。")
        self.assertEqual(e["data"]["text"], "结果 97/100。不是验收结果。")
        self.assertEqual(result["provenance"], e["provenance"])

    def test_user_tool_code_and_quote_are_protected(self):
        edit = [dict(before="不是验收结果。", after="")]
        for kind in ["user_input", "tool_call", "tool_result"]:
            with self.assertRaises(ValueError):
                apply_edits(self.event(kind=kind), edit)
        for body in [
            "```text\n不是验收结果。\n```",
            "~~~\n不是验收结果。\n~~~",
            "> 不是验收结果。",
            "`不是验收结果。`",
            "| 不是验收结果。 | 保留 |",
            "[不是验收结果。](https://example.com)",
        ]:
            with self.assertRaises(ValueError):
                apply_edits(self.event(body), edit)

    def test_ambiguous_edit_rejected(self):
        with self.assertRaises(ValueError):
            apply_edits(self.event("重复。重复。"), [dict(before="重复。", after="")])

    def test_invalid_edit_shape_rejected(self):
        with self.assertRaises(ValueError):
            apply_edits(self.event(), [{"before": "不是验收结果。"}])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "events.jsonl"
            source.write_text(json.dumps(self.event(), ensure_ascii=False) + "\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                render_cleaned(source, root / "out.md", [{"before": "不是验收结果。", "after": ""}])

    def test_full_render_keeps_all_events_and_rejects_unknown_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "events.jsonl"
            output = root / "clean.md"
            e = self.event()
            other = self.event("工具内容原样保留", "user_input")
            other["event_id"] = "e2"
            source.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in [e, other]) + "\n", encoding="utf-8")
            result = render_cleaned(source, output, [dict(event_id="e1", before="不是验收结果。", after="待验收。")])
            text = output.read_text(encoding="utf-8")
            self.assertEqual(result["events"], 2)
            self.assertIn("结果 97/100。待验收。", text)
            self.assertIn("工具内容原样保留", text)
            bad = root / "bad.md"
            with self.assertRaises(ValueError):
                render_cleaned(source, bad, [dict(event_id="missing", before="x", after="")])
            self.assertFalse(bad.exists())
            self.assertFalse((root / "bad.md.partial").exists())

    def test_cli_help_and_error_exit(self):
        res = subprocess.run([sys.executable, remove_defensive.__file__, "--help"], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("usage:", res.stdout.lower())


if __name__ == "__main__":
    unittest.main()
