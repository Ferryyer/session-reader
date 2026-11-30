"""Behavior checks with isolated transcripts; never writes to real app data."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

try:
    from . import export_all
    from . import read_sessions as reader
    from . import render_markdown as markdown
except ImportError:
    import export_all
    import read_sessions as reader
    import render_markdown as markdown


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.homes = {key: self.root / key for key in ("codex", "claude", "paseo")}
        self.sid = "00000000-0000-0000-0000-000000000001"
        self.path = self.homes["codex"] / "sessions" / f"rollout-{self.sid}.jsonl"
        self.path.parent.mkdir(parents=True)

    def write(self, path, rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def codex(self, typ="message", **extra):
        return {"timestamp": "2026-11-11T01:00:00Z", "type": "response_item",
                "payload": {"type": typ, **extra}}

    def read(self, **kwargs):
        args = argparse.Namespace(source="all", session=[self.sid], since=None, until=None, limit=0)
        for key, value in kwargs.items():
            setattr(args, key, value)
        out = io.StringIO()
        summary = reader.extract(reader.discover(self.homes), args, out)
        return [json.loads(line) for line in out.getvalue().splitlines()], summary

    def test_excludes_mirrors_reasoning_and_preserves_calls(self):
        self.write(self.path, [
            self.codex(role="user", content=[{"type": "input_text", "text": "task"}]),
            {"type": "event_msg", "payload": {"type": "user_message", "message": "task"}},
            self.codex("reasoning", summary=[{"text": "private"}]),
            self.codex(role="developer", content=[{"type": "input_text", "text": "private"}]),
            self.codex("function_call", name="exec", call_id="c", arguments='{"cmd":"ls"}'),
            self.codex("function_call_output", call_id="c", output="ok"),
            self.codex(role="assistant", content=[{"type": "output_text", "text": "done"}])])
        before = hashlib.sha256(self.path.read_bytes()).digest()
        events, summary = self.read()
        self.assertEqual([e["kind"] for e in events], ["user_input", "tool_call", "tool_result", "assistant_output"])
        self.assertEqual(events[1]["data"]["input"], {"cmd": "ls"})
        self.assertEqual(before, hashlib.sha256(self.path.read_bytes()).digest())
        self.assertNotIn("private", json.dumps(events))
        self.assertFalse(summary["issues"])

    def test_claude_tool_result_is_not_user_input(self):
        path = self.homes["claude"] / "projects" / "project" / "subagents" / "agent-one.jsonl"
        self.write(path, [{"type": "assistant", "uuid": "a", "sessionId": "parent", "message": {"content": [
            {"type": "thinking", "thinking": "secret"}, {"type": "tool_use", "id": "c", "name": "Read", "input": {"path": "x"}}]}},
            {"type": "user", "uuid": "b", "sessionId": "parent", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "c", "content": [{"type": "text", "text": "ok"},
                 {"type": "image", "source": {"data": "binary-secret"}}]}]}}])
        events, _ = self.read(session=["agent-one"])
        self.assertEqual([e["kind"] for e in events], ["tool_call", "tool_result"])
        self.assertEqual(events[0]["native_session_id"], "parent")
        self.assertNotIn("secret", json.dumps(events))

    def test_tail_is_deferred_and_completed_later(self):
        row = self.codex(role="user", content="hello")
        self.path.write_text(json.dumps(row))
        events, summary = self.read()
        self.assertFalse(events)
        self.assertEqual(summary["issues"][0]["status"], "incomplete_tail")
        with self.path.open("a") as stream:
            stream.write("\n")
        events, _ = self.read()
        self.assertEqual(len(events), 1)

    def test_time_range_uses_events_and_excludes_upper_bound(self):
        self.write(self.path, [self.codex(role="user", content="hello")])
        events, _ = self.read(since=reader.instant("2026-11-11T09:00:00+08:00"))
        self.assertEqual(len(events), 1)
        events, _ = self.read(until=reader.instant("2026-11-11T09:00:00+08:00"))
        self.assertFalse(events)

    def test_paseo_link_missing_and_archive_deduplication(self):
        self.write(self.path, [self.codex(role="user", content="hello")])
        archive = self.homes["codex"] / "archived_sessions" / self.path.name
        self.write(archive, [self.codex(role="user", content="hello")])
        for agent, sid in [("linked", self.sid), ("missing", "lost")]:
            self.write(self.homes["paseo"] / "agents" / f"{agent}.json", [{"id": agent, "provider": "codex", "persistence": {"sessionId": sid}}])
        events, _ = self.read(source="paseo", session=["linked"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["paseo"][0]["agent_id"], "linked")
        inventory = reader.discover(self.homes)
        self.assertEqual(inventory["missing"][0]["status"], "missing_transcript")
        first_id = events[0]["event_id"]
        self.path.unlink()
        events, _ = self.read(source="paseo", session=["linked"])
        self.assertEqual(events[0]["event_id"], first_id)

    def test_snapshot_does_not_read_new_append_and_reports_bad_line(self):
        self.path.write_text("broken\n")
        size = self.path.stat().st_size
        with self.path.open("a") as stream:
            stream.write(json.dumps(self.codex(role="user", content="later")) + "\n")
        issues = []
        self.assertFalse(list(reader.rows(self.path, size, issues)))
        self.assertEqual(issues[0]["status"], "invalid_json_record")

    def test_limit_reports_incomplete_sample(self):
        self.write(self.path, [self.codex(role="user", content="one"), self.codex(role="assistant", content="two")])
        events, summary = self.read(limit=1)
        self.assertEqual(len(events), 1)
        self.assertTrue(summary["limit_reached"])

    def test_output_cannot_overwrite_or_write_into_source(self):
        script = Path(reader.__file__)
        common = [sys.executable, str(script), "list"]
        for name, root in self.homes.items():
            common.extend([f"--{name}-home", str(root)])
        source_target = self.homes["codex"] / "bad.json"
        result = subprocess.run(common + ["--output", str(source_target)], capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(source_target.exists())
        output = self.root / "inventory.json"
        result = subprocess.run(common + ["--output", str(output)], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        before = output.read_bytes()
        result = subprocess.run(common + ["--output", str(output)], capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(before, output.read_bytes())
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)

    def test_instant_handles_lowercase_z_and_nanoseconds(self):
        parsed = reader.instant("2026-11-11T01:02:03.123456789z")
        self.assertEqual(parsed.isoformat(), "2026-11-11T01:02:03.123456+00:00")
        with self.assertRaises(ValueError):
            reader.instant("2026-11-11T01:02:03")

    def test_export_all_and_render_markdown_options(self):
        self.write(self.path, [self.codex(role="user", content="hello"), self.codex(role="assistant", content="world")])
        out_dir = self.root / "export-out"
        summary = export_all.export(out_dir, self.homes, tz_name="UTC", lang="en")
        self.assertEqual(summary["sessions"], 1)
        self.assertEqual(summary["events"], 2)
        self.assertEqual(summary["codex_unarchived"], 1)
        self.assertEqual(summary["codex_archived"], 0)
        session_dir = out_dir / "sessions" / f"codex-{self.sid}"
        events_file = session_dir / "events.jsonl"
        md_file = session_dir / "01-expanded.md"
        self.assertEqual(out_dir.stat().st_mode & 0o777, 0o700)
        self.assertEqual(events_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(md_file.stat().st_mode & 0o777, 0o600)
        md_text = md_file.read_text(encoding="utf-8")
        self.assertIn("# Session Transcript · Expanded Markdown", md_text)
        self.assertIn("2026-11-11 01:00:00 +00:00", md_text)
        with self.assertRaises(ValueError):
            markdown.resolve_tz("Invalid/Zone_Does_Not_Exist")

    def test_all_scripts_support_help_flag(self):
        for mod in (reader, export_all, markdown):
            res = subprocess.run([sys.executable, mod.__file__, "--help"], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("usage:", res.stdout.lower())


if __name__ == "__main__":
    unittest.main()
