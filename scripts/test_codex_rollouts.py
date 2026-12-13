"""Version selection and history boundaries using only invented local logs."""
from contextlib import closing, redirect_stdout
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
    from . import export_all, read_sessions as reader
except ImportError:
    import export_all
    import read_sessions as reader


THREAD, VERSION, PARENT, ROOT = [f"00000000-0000-0000-0000-{n:012d}" for n in range(1, 5)]
PREFIX = "rollout-2026-01-02T03-04-05-"


class CodexRollouts(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.homes = {key: self.root / key for key in ("codex", "claude", "paseo")}
        self.output = self.root / "out"

    def log(self, thread=THREAD, version=None, archived=False, text="sample", meta=None):
        folder = "archived_sessions" if archived else "sessions"
        stem = PREFIX + thread + ("_" + version if version else "")
        path = self.homes["codex"] / folder / (stem + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        header = {"type": "session_meta", "payload": {"id": thread, **(meta or {})}}
        row = {"type": "response_item", "ordinal": 9, "payload": {
            "type": "message", "id": "msg", "role": "assistant", "content": text,
        }}
        path.write_bytes((json.dumps(header) + "\n" + json.dumps(row) + "\n").encode())
        return path

    def cli(self, action, *options, expected=0):
        cmd = ([export_all.__file__, str(self.output)] if action == "export" else
               [reader.__file__, action])
        for provider, path in self.homes.items():
            cmd.extend([f"--{provider}-home", str(path)])
        proc = subprocess.run([sys.executable, *cmd, *options], capture_output=True, encoding="utf-8")
        self.assertEqual(proc.returncode, expected, proc.stderr)
        return proc

    def load(self, filename):
        return json.loads((self.output / filename).read_text(encoding="utf-8"))

    def test_stable_thread_matches_reverted_version_without_original(self):
        path = self.log(version=VERSION)
        item, = json.loads(self.cli("list", "--session", THREAD).stdout)["sessions"]
        self.assertEqual((item["thread_id"], item["rollout_id"], item["session_id"]),
                         (THREAD, VERSION, VERSION))
        first = json.loads(self.cli("read", "--session", THREAD).stdout)
        self.assertEqual(first, json.loads(self.cli("read", "--session", VERSION).stdout))
        self.assertEqual(first, json.loads(self.cli("read", "--rollout", VERSION).stdout))
        self.assertEqual((first["session_id"], first["native_session_id"]), (VERSION, THREAD))
        prov = first["provenance"]
        self.assertEqual((prov["line"], prov["ordinal"]), (2, 9))
        source = path.read_bytes()[prov["byte_start"]:prov["byte_end"]]
        self.assertEqual(json.loads(source)["payload"]["content"], first["data"]["text"])
        self.cli("export", "--session", THREAD)
        self.assertEqual(self.load("run-summary.json")["unmatched_session_ids"], [])

    def test_copies_deduplicate_within_each_version_and_share_thread_title(self):
        original = self.log()
        self.log(version=VERSION)
        self.log(version=VERSION, archived=True)
        db = self.homes["codex"] / "state_1.sqlite"
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("create table threads (id text, title text)")
            conn.execute("insert into threads values (?, ?)", (THREAD, "Example title"))
            conn.commit()
        before = {p: p.read_bytes() for p in self.homes["codex"].rglob("*") if p.is_file()}
        self.cli("export", "--session", THREAD)
        manifest = self.load("manifest.json")
        self.assertEqual(len(manifest), 2)
        self.assertEqual({r["rollout_id"] for r in manifest}, {THREAD, VERSION})
        ids = set()
        for record in manifest:
            self.assertEqual(record["title"], "Example title")
            self.assertEqual(record["thread_id"], THREAD)
            self.assertFalse(record["archived"])
            sid = record["session_id"]
            self.assertEqual(sid, record["rollout_id"])
            self.assertEqual(len(record["source_files"]), 1 if sid == THREAD else 2)
            event = self.load(f"sessions/codex-{sid}/events.jsonl")
            ids.add(event["event_id"])
        self.assertEqual(len(ids), 2)
        selected = json.loads(self.cli("read", "--rollout", THREAD).stdout)
        self.assertEqual(selected["provenance"]["path"], str(original))
        self.assertIn(selected["event_id"], ids)
        self.assertEqual(before, {p: p.read_bytes() for p in self.homes["codex"].rglob("*") if p.is_file()})

    def test_paseo_link_matches_thread_but_rollout_excludes_older_copy_and_claude(self):
        self.log(text="excluded-original")
        current = self.log(version=VERSION)
        claude = self.homes["claude"] / "projects" / (VERSION + ".jsonl")
        claude.parent.mkdir(parents=True)
        claude.write_text('{"type":"user","message":{"content":"excluded-provider"}}\n')
        link = self.homes["paseo"] / "agents" / "linked.json"
        link.parent.mkdir(parents=True)
        link.write_text(json.dumps({"provider": "codex", "persistence": {
            "sessionId": THREAD, "nativeHandle": VERSION,
        }}))
        linked = json.loads(self.cli("list", "--source", "paseo", "--session", "linked").stdout)
        self.assertEqual([len(s["paseo"]) for s in linked["sessions"]], [1, 1])
        read = json.loads(self.cli("read", "--rollout", VERSION).stdout)
        self.assertEqual(read["provenance"]["path"], str(current))
        self.cli("export", "--source", "paseo", "--rollout", VERSION, "--rollout", ROOT)
        summary = self.load("run-summary.json")
        self.assertEqual((summary["sessions"], summary["events"]), (1, 1))
        self.assertEqual(summary["unmatched_rollout_ids"], [ROOT])
        self.assertEqual(self.load("manifest.json")[0]["source_files"], [str(current)])

    def test_prefix_is_reported_without_opening_it_or_copying_header_text(self):
        self.log(thread=PARENT, text="excluded-parent")
        version = self.log(version=VERSION, meta={
            "session_id": ROOT, "forked_from_id": PARENT, "forked_from_ordinal_exclusive": 5,
            "subagent_history_start_ordinal": 6,
            "source": {"subagent": {"thread_spawn": {"parent_thread_id": PARENT}}},
            "history_base": {"thread_id": THREAD, "end_ordinal_exclusive": 8, "end_byte_offset": 95},
            "cwd": "excluded-dir", "base_instructions": {"text": "excluded-instructions"},
            "creator_user_id": "excluded-user", "creator_account_id": "excluded-account",
        })
        self.log(text="excluded-prefix")
        with patch.object(reader, "rows", wraps=reader.rows) as opened, redirect_stdout(io.StringIO()):
            result = export_all.export(self.output, self.homes, rollouts=[VERSION])
        self.assertEqual([c.args[0] for c in opened.call_args_list], [version])
        self.assertEqual(result["issues"][0]["issues"][0]["status"], "history_prefix_not_included")
        self.assertEqual(self.load(f"sessions/codex-{VERSION}/events.jsonl")["codex_lineage"], {
            "root_session_id": ROOT, "parent_thread_id": PARENT, "forked_from_id": PARENT,
            "subagent_history_start_ordinal": 6, "forked_from_ordinal_exclusive": 5,
            "history_base": {"rollout_id": THREAD, "end_ordinal_exclusive": 8, "end_byte_offset": 95},
        })
        for path in self.output.rglob("*"):
            if path.is_file():
                self.assertNotIn("excluded-", path.read_text(encoding="utf-8"))

    def test_malformed_metadata_cannot_inject_arbitrary_values(self):
        self.assertEqual(reader.codex_lineage([]), {})
        self.assertEqual(reader.codex_lineage({
            "session_id": "arbitrary", "forked_from_id": {}, "parent_thread_id": PARENT,
            "source": {"subagent": {"thread_spawn": {"parent_thread_id": THREAD}}},
            "forked_from_ordinal_exclusive": True, "subagent_history_start_ordinal": -5,
            "history_base": {"thread_id": THREAD, "end_ordinal_exclusive": 8, "end_byte_offset": []},
        }), {"parent_thread_id": PARENT})
        self.log(version=VERSION, meta={"id": PARENT})
        proc = self.cli("read", "--rollout", VERSION, expected=2)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(json.loads(proc.stderr)["issues"][0]["status"], "thread_id_mismatch")

    def test_missing_and_invalid_selections(self):
        self.log(version=VERSION)
        for action in ("read", "export"):
            self.cli(action, "--session", THREAD, "--rollout", VERSION, expected=2)
            self.cli(action, "--source", "claude", "--rollout", VERSION, expected=2)
            self.cli(action, "--rollout", THREAD, expected=2)
        self.assertEqual(self.load("manifest.json"), [])
        self.assertEqual(self.load("run-summary.json")["unmatched_rollout_ids"], [THREAD])

    def test_legacy_names_use_the_same_transcript_key(self):
        for stem in ["example", "renamed-" + THREAD, PREFIX + THREAD,
                     "rollout-2026-02-31T03-04-05-" + VERSION + "_" + THREAD]:
            sid = THREAD if stem.endswith(THREAD) else stem
            self.assertEqual(reader.transcript_ids("codex", stem), {
                "session_id": sid, "thread_id": sid, "rollout_id": sid,
            })
            self.assertEqual(reader.transcript_ids("claude", stem), {"session_id": stem})


if __name__ == "__main__":
    unittest.main()
