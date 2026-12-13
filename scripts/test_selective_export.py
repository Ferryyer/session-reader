"""End-to-end selection checks using only temporary, invented transcripts."""

import argparse
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

try:
    from . import export_all
except ImportError:
    import export_all


class SelectiveExportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.homes = {key: self.root / key for key in ("codex", "claude", "paseo")}
        self.output = self.root / "selected"
        self.codex = self.homes["codex"] / "sessions" / "shared.jsonl"
        self.claude = self.homes["claude"] / "projects" / "sample" / "shared.jsonl"
        self.row = {
            "type": "response_item",
            "timestamp": "2026-01-02T03:04:05Z",
            "payload": {"type": "message", "role": "user", "content": "hello"},
        }
        self.write(self.codex, self.row)
        self.write(
            self.claude, {"type": "assistant", "message": {"content": "other provider"}}
        )

    @staticmethod
    def write(path, record):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record) + "\n", encoding="utf-8")

    def link(self, alias, sid):
        self.write(
            self.homes["paseo"] / "agents" / (alias + ".json"),
            {"id": alias, "provider": "codex", "persistence": {"sessionId": sid}},
        )

    def run_export(self, *options, expected=0):
        cmd = [sys.executable, export_all.__file__, str(self.output), *options]
        for provider, home in self.homes.items():
            cmd.extend([f"--{provider}-home", str(home)])
        result = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(result.returncode, expected, result.stderr)
        return result

    def load(self, name):
        return json.loads((self.output / name).read_text(encoding="utf-8"))

    def test_choose_one_provider_and_multiple_ids_without_opening_unrelated_logs(self):
        self.write(self.codex.with_name("other.jsonl"), self.row)
        self.write(self.codex.with_name("unrelated.jsonl"), self.row)
        self.link("missing-alias", "absent")
        original = export_all.reader.rows
        opened = []

        def recording_rows(path, *args):
            opened.append(path)
            return original(path, *args)

        with (
            patch.object(export_all.reader, "rows", recording_rows),
            patch("sys.stdout", io.StringIO()),
        ):
            summary = export_all.export(
                self.output,
                self.homes,
                source="codex",
                sessions=["shared", "other", "shared"],
            )
        self.assertCountEqual(opened, [self.codex, self.codex.with_name("other.jsonl")])
        self.assertEqual((summary["sessions"], summary["events"]), (2, 2))
        self.assertEqual(summary["missing"], [])
        self.assertEqual(len(self.load("manifest.json")), 2)
        for path in self.output.rglob("*"):
            if path.is_file():
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                for excluded in ("unrelated", "missing-alias", "other provider"):
                    self.assertNotIn(excluded, path.read_text(encoding="utf-8"))

    def test_paseo_alias_matches_archived_copy_and_hides_unselected_metadata(self):
        self.write(self.homes["codex"] / "archived_sessions" / "shared.jsonl", self.row)
        self.link("wanted", "shared")
        self.link("omit-alias", "shared")
        self.link("unmatched", "absent")
        (self.homes["paseo"] / "agents" / "omit-invalid.json").write_text("{")
        before = self.codex.read_bytes()
        self.run_export(
            "--source", "paseo", "--session", "wanted", "--session", "unmatched"
        )
        summary = self.load("run-summary.json")
        self.assertEqual((summary["sessions"], summary["events"]), (1, 1))
        self.assertEqual(summary["missing"][0]["session_id"], "absent")
        self.assertEqual(summary["unmatched_session_ids"], ["unmatched"])
        self.assertEqual(len(self.load("inventory.json")["sessions"]), 2)
        folder = self.output / "sessions" / "codex-shared"
        event = self.load(folder / "events.jsonl")
        self.assertEqual(event["paseo"][0]["agent_id"], "wanted")
        self.assertEqual(event["provenance"]["byte_end"], len(before))
        self.assertIn("hello", (folder / "01-expanded.md").read_text(encoding="utf-8"))
        for path in self.output.rglob("*"):
            if path.is_file():
                self.assertNotIn("omit-", path.read_text(encoding="utf-8"))
        self.run_export("--session", "wanted", expected=1)
        self.assertEqual(self.codex.read_bytes(), before)

    def run_reader(self, command, *options):
        args = [sys.executable, export_all.reader.__file__, command, *options]
        for name, home in self.homes.items():
            args.extend([f"--{name}-home", str(home)])
        return subprocess.run(args, capture_output=True, text=True, check=True)

    def test_list_and_read_share_alias_and_discovery_privacy(self):
        self.link("wanted", "shared")
        self.link("withheld", "shared")
        self.link("unselected-missing", "absent")
        for name in ("broken-a", "broken-b"):
            (self.homes["paseo"] / "agents" / (name + ".json")).write_text("{")
        self.write(self.homes["codex"] / "archived_sessions" / "shared.jsonl", self.row)
        options = ("--source", "paseo", "--session", "wanted")
        listing = self.run_reader("list", *options)
        events = self.run_reader("read", *options)
        inventory = json.loads(listing.stdout)
        self.assertEqual(len(inventory["sessions"]), 2)
        self.assertEqual(set(inventory["sources"]), {"codex", "paseo", "multica"})
        self.assertEqual(inventory["missing"], [])
        self.assertEqual(len(events.stdout.splitlines()), 1)
        event = json.loads(events.stdout)
        self.assertEqual([p["agent_id"] for p in event["paseo"]], ["wanted"])
        self.assertEqual(event["provenance"]["byte_end"], self.codex.stat().st_size)
        for result in (listing, events):
            for name in ("withheld", "unselected-missing", "broken-a", "broken-b"):
                self.assertNotIn(name, result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stderr)["issues"],
                             [{"status": "invalid_paseo_metadata", "count": 2}])

    def test_filtered_read_keeps_selected_parse_diagnostics(self):
        self.link("wanted", "shared")
        self.write(self.codex.with_name("skip.jsonl"), self.row)
        with self.codex.open("ab") as stream:
            stream.write(b"broken\n")
        result = self.run_reader("read", "--session", "wanted")
        self.assertEqual(json.loads(result.stderr)["issues"], [
            {"path": str(self.codex.resolve()), "line": 2, "status": "invalid_json_record"}
        ])
        self.assertNotIn("skip.jsonl", result.stdout + result.stderr)

    def test_provider_listing_does_not_scan_other_native_folders(self):
        reader = export_all.reader
        args = ["session-reader", "list", "--source", "codex"]
        for name, home in self.homes.items():
            args.extend([f"--{name}-home", str(home)])
        original = Path.rglob
        scanned = []

        def trace(path, *args, **kwargs):
            scanned.append(path)
            return original(path, *args, **kwargs)

        with patch.object(Path, "rglob", trace), patch.object(sys, "argv", args), \
             patch("sys.stdout", io.StringIO()) as output, patch("sys.stderr", io.StringIO()):
            self.assertEqual(reader.main(), 0)
        self.assertNotIn(self.claude.parents[1].resolve(), scanned)
        self.assertIn(self.codex.parent.resolve(), scanned)
        self.assertNotIn("claude", json.loads(output.getvalue())["sources"])

    def test_api_filters_do_not_mutate_a_reusable_inventory(self):
        reader = export_all.reader
        self.link("first-alias", "shared")
        self.link("second-alias", "shared")
        inventory = reader.discover(self.homes)
        before = json.dumps(inventory)
        ids = set()
        for alias in ("first-alias", "second-alias", "shared"):
            out = io.StringIO()
            args = argparse.Namespace(source="codex", session=[alias], since=None, until=None,
                                      limit=0)
            reader.extract(inventory, args, out)
            event = json.loads(out.getvalue())
            ids.add(event["event_id"])
            links = sorted(link["agent_id"] for link in event["paseo"])
            self.assertEqual(links, ["first-alias", "second-alias"] if alias == "shared" else [alias])
        self.assertEqual(len(ids), 1)
        self.assertEqual(json.dumps(inventory), before)

    def test_claude_selection_does_not_use_codex_title_for_same_id(self):
        with sqlite3.connect(self.homes["codex"] / "state_1.sqlite") as db:
            db.execute("create table threads (id text, title text)")
            db.execute("insert into threads values ('shared', 'unrelated Codex title')")
        db.close()
        self.run_export("--source", "claude", "--session", "shared")
        self.assertEqual(self.load("manifest.json")[0]["title"], "shared")
        self.assertEqual(self.load("run-summary.json")["providers"], {"claude": 1})

    def test_repeatable_cli_ids_keep_titles_scoped_to_codex(self):
        self.write(self.codex.with_name("second.jsonl"), self.row)
        db = sqlite3.connect(self.homes["codex"] / "state_1.sqlite")
        try:
            db.execute("create table threads (id text, title text)")
            db.execute("insert into threads values ('shared', 'Codex only')")
            db.commit()
        finally:
            db.close()
        self.run_export("--session", "shared", "--session", "second")
        titles = {
            (item["provider"], item["session_id"]): item["title"]
            for item in self.load("manifest.json")
        }
        self.assertEqual(
            titles,
            {
                ("codex", "shared"): "Codex only",
                ("codex", "second"): "second",
                ("claude", "shared"): "shared",
            },
        )

    def test_missing_id_returns_two_with_empty_manifest(self):
        self.run_export("--session", "unknown", expected=2)
        self.assertEqual(self.load("manifest.json"), [])
        self.assertEqual(self.load("inventory.json")["sessions"], [])
        self.assertEqual(self.load("run-summary.json")["sessions"], 0)
        self.assertFalse((self.output / "sessions").exists())
        self.assertEqual(
            self.load("run-summary.json")["unmatched_session_ids"], ["unknown"]
        )

    def test_filtered_export_preserves_all_source_boundaries(self):
        for folder in self.homes.values():
            with self.subTest(folder=folder.name), self.assertRaises(ValueError):
                export_all.export(
                    folder / "export", self.homes, source="codex", sessions=["shared"]
                )
            self.assertFalse((folder / "export").exists())

    def test_paseo_source_alone_excludes_unlinked_transcripts(self):
        self.link("linked", "shared")
        self.write(self.codex.with_name("unlinked.jsonl"), self.row)
        self.run_export("--source", "paseo")
        self.assertEqual(self.load("run-summary.json")["providers"], {"codex": 1})
        self.assertEqual(self.load("manifest.json")[0]["session_id"], "shared")
