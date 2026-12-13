"""Read-only snapshot checks for plain and compressed Codex transcripts."""
import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

try:
    from . import export_all, read_sessions as reader
except ImportError:
    import export_all
    import read_sessions as reader


zstd = reader.zstd_module()
THREAD = "00000000-0000-0000-0000-000000000001"
VERSION = "00000000-0000-0000-0000-000000000002"
NAME = f"rollout-2026-01-02T03-04-05-{THREAD}_{VERSION}.jsonl"


def record(text):
    value = {"type": "response_item", "payload": {
        "type": "message", "role": "user", "content": text,
    }}
    return json.dumps(value, ensure_ascii=False).encode() + b"\n"


class LogFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.homes = {k: self.root / k for k in ("codex", "claude", "paseo")}
        folder = self.homes["codex"] / "archived_sessions"
        folder.mkdir(parents=True)
        self.compressed = folder / (NAME + ".zst")
        self.plain = folder / NAME

    def run_cli(self, action, *args, code=0):
        module = export_all if action == "export" else reader
        cmd = [module.__file__, str(self.root / "out") if action == "export" else action, *args]
        for key, path in self.homes.items():
            cmd.extend([f"--{key}-home", str(path)])
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", cmd), patch.object(export_all.os, "umask"):
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(module.main(), code, err.getvalue())
        return out.getvalue(), err.getvalue()


class SnapshotTests(LogFixture):
    def test_plain_precedence_is_local_and_only_codex_zst_files_are_discovered(self):
        self.plain.write_bytes(record("plain"))
        self.compressed.write_bytes(b"not a valid stream")
        for name in ("temp.jsonl.zst.tmp", "temp.jsonl.bak", "temp.zst"):
            self.plain.with_name(name).write_bytes(b"ignored")
        claude = self.homes["claude"] / "projects"
        claude.mkdir(parents=True)
        (claude / "other.jsonl.zst").write_bytes(b"ignored")
        with patch.object(reader, "zstd_module", side_effect=AssertionError("unexpected decoder")):
            out, err = self.run_cli("read", "--rollout", VERSION)
            event = json.loads(out)
            self.assertEqual(event["data"]["text"], "plain")
            self.assertNotIn("compression", event["provenance"])
            self.assertEqual(json.loads(err)["issues"], [])
            self.assertEqual(len(reader.discover(self.homes)["sessions"]), 1)
        active = self.homes["codex"] / "sessions"
        active.mkdir()
        (active / self.compressed.name).write_bytes(b"other directory")
        self.assertEqual(len(reader.discover(self.homes)["sessions"]), 2)

    def test_unavailable_decoder_keeps_listing_and_other_sources_but_signals_failure(self):
        self.compressed.write_bytes(b"never decoded")
        self.plain.with_name("another.jsonl").write_bytes(record("other"))
        with patch.object(reader, "zstd_module", return_value=None):
            listing, _ = self.run_cli("list", "--rollout", VERSION)
            item, = json.loads(listing)["sessions"]
            self.assertEqual(item["status"], "zstd_unavailable")
            self.assertEqual((item["thread_id"], item["rollout_id"]), (THREAD, VERSION))
            self.assertTrue(item["archived"])
            out, err = self.run_cli("read", "--session", THREAD, code=1)
            self.assertFalse(out)
            issue, = json.loads(err)["issues"]
            self.assertEqual(issue["status"], "zstd_unavailable")
            self.assertIn("3.14", issue["requires"])
            self.run_cli("export", code=1)
            run = json.loads((self.root / "out/run-summary.json").read_text(encoding="utf-8"))
            self.assertEqual((run["sessions"], run["events"]), (2, 1))
            self.assertEqual(run["issues"][0]["issues"], [issue])

    def test_unselected_archive_never_opens(self):
        self.compressed.write_bytes(b"unreadable")
        self.plain.with_name("selected.jsonl").write_bytes(record("selected"))
        with patch.object(reader, "rows", wraps=reader.rows) as opened:
            out, err = self.run_cli("read", "--session", "selected")
        self.assertEqual(json.loads(out)["data"]["text"], "selected")
        self.assertFalse(json.loads(err)["issues"])
        self.assertEqual([c.args[0].name for c in opened.call_args_list], ["selected.jsonl"])

    def test_buffering_cannot_read_past_snapshot_and_shrink_is_reported(self):
        stream = io.BytesIO(b"abc\ndef\n")
        with io.BufferedReader(reader.Snapshot(stream, 4)) as snapshot:
            self.assertEqual(snapshot.read(1), b"a")
            self.assertEqual(stream.tell(), 4)
            self.assertEqual(snapshot.read(), b"bc\n")
        self.plain.write_bytes(record("short"))
        issues = []
        list(reader.rows(self.plain, self.plain.stat().st_size + 2, issues))
        self.assertEqual(issues[0]["status"], "read_failed")

    def test_destination_failure_is_never_recorded_as_a_source_error(self):
        self.plain.write_bytes(record("ok"))
        args = argparse.Namespace(source="all", session=[], since=None, until=None, limit=0)
        out = io.StringIO()
        with patch.object(out, "write", side_effect=OSError("destination full")):
            with self.assertRaisesRegex(OSError, "destination full"):
                reader.extract(reader.discover(self.homes), args, out)


@unittest.skipUnless(zstd, "requires Python 3.14+ with compression.zstd")
class ZstdTests(LogFixture):
    def test_compressed_version_has_logical_offsets_and_same_event_id_as_plain(self):
        header = json.dumps({"type": "session_meta", "payload": {"id": THREAD}}).encode() + b"\r\n"
        message = record("示例" * 13000)
        packed = zstd.compress(header + message)
        self.compressed.write_bytes(packed)
        listing, _ = self.run_cli("list", "--session", THREAD)
        item, = json.loads(listing)["sessions"]
        self.assertEqual((item["compression"], item["size_bytes"]), ("zstd", len(packed)))
        self.run_cli("export", "--rollout", VERSION, "--lang", "en")
        folder = self.root / "out" / "sessions" / ("codex-" + VERSION)
        event = json.loads((folder / "events.jsonl").read_text(encoding="utf-8"))
        prov = event["provenance"]
        self.assertEqual((prov["compression"], prov["byte_space"]), ("zstd", "decompressed"))
        self.assertEqual((prov["line"], prov["snapshot_size_bytes"]), (2, len(packed)))
        self.assertEqual((prov["byte_start"], prov["byte_end"]), (len(header), len(header + message)))
        rendered = (folder / "01-expanded.md").read_text(encoding="utf-8")
        self.assertIn("decompressed line 2", rendered)
        self.assertIn(f"<{self.compressed}>", rendered)
        self.assertEqual(list(self.compressed.parent.iterdir()), [self.compressed])
        self.assertEqual(self.compressed.read_bytes(), packed)
        self.plain.write_bytes(header + message)
        plain, _ = self.run_cli("read", "--session", THREAD)
        self.assertEqual(json.loads(plain)["event_id"], event["event_id"])

    def test_concatenated_frames_ignore_later_appends_and_defer_partial_json(self):
        one, two = record("one"), record("two")
        packed = zstd.compress(one[:12]) + zstd.compress(one[12:] + two + b'{"open"')
        self.compressed.write_bytes(packed)
        with self.compressed.open("ab") as stream:
            stream.write(zstd.compress(b":true}\n" + record("outside snapshot")))
        issues = []
        rows = list(reader.rows(self.compressed, len(packed), issues))
        self.assertEqual([r[:3] for r in rows], [(1, 0, len(one)), (2, len(one), len(one + two))])
        self.assertEqual([(i["status"], i["line"]) for i in issues], [("incomplete_tail", 3)])

    def test_corrupt_and_truncated_archives_do_not_drop_other_complete_frames(self):
        complete = zstd.compress(record("intact"))
        for tail, status in [(b"invalid frame", "zstd_invalid"),
                             (zstd.compress(record("incomplete"))[:-1], "zstd_truncated")]:
            with self.subTest(status=status):
                self.compressed.write_bytes(complete + tail)
                out, err = self.run_cli("read", "--rollout", VERSION, code=1)
                self.assertEqual(json.loads(out)["data"]["text"], "intact")
                self.assertEqual(json.loads(err)["issues"], [{"path": str(self.compressed), "status": status}])
        self.compressed.write_bytes(b"")
        self.run_cli("export", "--rollout", VERSION, code=1)
        result = json.loads((self.root / "out/run-summary.json").read_text(encoding="utf-8"))
        self.assertEqual(result["events"], 0)
        self.assertEqual(result["issues"][0]["issues"][0]["status"], "zstd_truncated")

    def test_oversized_record_skipped_in_chunks_preserves_following_offsets(self):
        big, small = record("x" * 200000), record("tail")
        self.compressed.write_bytes(zstd.compress(big + small))
        with patch.object(reader, "MAX_ZSTD_LINE", len(small)):
            out, err = self.run_cli("read", "--rollout", VERSION, code=1)
        event = json.loads(out)
        self.assertEqual(event["data"]["text"], "tail")
        self.assertEqual(event["provenance"]["byte_start"], len(big))
        self.assertEqual(json.loads(err)["issues"][0]["status"], "zstd_record_too_large")


if __name__ == "__main__":
    unittest.main()
