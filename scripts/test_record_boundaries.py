"""Recover usable blocks and provenance from synthetic, mixed-quality snapshots."""
import argparse
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

try:
    from . import export_all, read_sessions as reader, render_markdown as markdown
except ImportError:
    import export_all
    import read_sessions as reader
    import render_markdown as markdown


def message(content):
    return {"type": "response_item", "payload": {
        "type": "message", "role": "user", "content": content,
    }}


def result(value):
    return {"type": "response_item", "payload": {
        "type": "function_call_output", "output": value,
    }}


def line(row):
    return json.dumps(row).encode("utf-8") + b"\n"


def text(value):
    return {"type": "text", "text": value}


class MixedRecords(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.homes = {key: self.root / key for key in ("codex", "claude", "paseo")}
        self.codex = self.homes["codex"] / "sessions" / "demo.jsonl"
        self.claude = self.homes["claude"] / "projects" / "demo.jsonl"
        for path in (self.codex, self.claude):
            path.parent.mkdir(parents=True)

    def read(self, since=None):
        args = argparse.Namespace(source="all", session=[], since=since, until=None, limit=0)
        out = io.StringIO()
        report = reader.extract(reader.discover(self.homes), args, out)
        output = out.getvalue().encode("utf-8")
        events = [json.loads(raw) for raw in output.split(b"\n") if raw]
        json.dumps(events, allow_nan=False)
        return events, [(item["line"], item["status"]) for item in report["issues"]]

    def test_broken_rows_do_not_move_following_lines_in_plain_or_zstd(self):
        prefix = b"".join([
            b'{"x":"\xff"}\n', line(message("\ud800")), line({"\udfff": "bad key"}),
            line(result(float("nan"))), line(result(float("-inf"))),
            b'{"bad":1e9999}\n', b'{"x":' + b"[" * 5000 + b"]" * 5000 + b"}\n",
            line(result("deep")).replace(b'"deep"', b"[" * 150 + b"]" * 150),
            (json.dumps(message("other encoding")) + "\n").encode("utf-16-be"),
        ])
        final = line(message("still here \U0001f642"))
        cases = [(".jsonl", prefix + final)]
        zstd = reader.zstd_module()
        if zstd:
            cases.append((".jsonl.zst", zstd.compress(prefix + final)))
        ids = []
        for suffix, contents in cases:
            with self.subTest(suffix=suffix):
                self.homes["codex"] = self.root / ("case" + suffix)
                path = self.homes["codex"] / "sessions" / ("demo" + suffix)
                path.parent.mkdir(parents=True)
                path.write_bytes(contents)
                events, issues = self.read()
                self.assertEqual(issues, [(i, "invalid_json_record") for i in range(1, 10)])
                self.assertEqual(len(events), 1)
                event = events[0]
                self.assertEqual(event["data"]["text"], "still here \U0001f642")
                info = event["provenance"]
                self.assertEqual((info["line"], info["byte_start"], info["byte_end"]),
                                 (10, len(prefix), len(prefix + final)))
                ids.append(event["event_id"])
                self.assertEqual(contents, path.read_bytes())
        self.assertEqual(len(set(ids)), 1)

    def test_partial_messages_keep_valid_siblings_and_report_once_per_line(self):
        content = [text("first"), text({"type": "thinking", "text": "omit-this"}),
                   {"type": ["bad"]}, text(None), 7, text("last")]
        self.codex.write_bytes(
            line({"type": "response_item", "payload": ["bad"]}) +
            line(message(content)) + line(message({"unknown": True})) +
            line(message([{"type": "reasoning"}, {"type": "unknown"}])) +
            line(message("next"))
        )
        events, issues = self.read()
        self.assertEqual([e["data"]["text"] for e in events], ["first\nlast", "next"])
        self.assertEqual(issues, [(i, "invalid_event_shape") for i in (1, 2, 3)])
        self.claude.write_bytes(
            line({"type": "assistant", "message": 1}) +
            line({"type": "user", "message": {"content": content}}) +
            line({"type": "assistant", "message": {"content": "reply"}})
        )
        events, issues = self.read()
        self.assertEqual([e["data"]["text"] for e in events[2:]], ["first", "last", "reply"])
        self.assertEqual(issues[-2:], [(1, "invalid_event_shape"), (2, "invalid_event_shape")])
        self.assertNotIn("omit-this", json.dumps(events))

    def test_media_and_private_blocks_do_not_leak_into_either_output(self):
        refs = [
            {"type": "image_url", "url": " \tDaTa:image/png;base64,omit-this"},
            {"type": "image", "file_id": ["omit-this"], "url": "d\naTa:omit-this"},
            {"type": "document", "mime_type": {"body": "omit-this"}, "path": " DATA:omit-this"},
            {"type": "input_audio", "image_url": "data:audio/wav,omit-this"},
            {"type": " Input_Image ", "url": "https://example.org/ref", "data": "omit-this"},
            {"type": "image", "path": "figure.png", "file_id": "id", "mime_type": "image/png"},
            {"type": "ThInKiNg", "text": "omit-this"},
        ]
        self.codex.write_bytes(line(message(refs)) + line(result({"rows": refs})))
        self.claude.write_bytes(line({"type": "user", "message": {"content": [
            {"type": "tool_result", "content": refs},
        ]}}))
        with redirect_stdout(io.StringIO()):
            summary = export_all.export(self.root / "export", self.homes)
        self.assertEqual(summary["events"], 3)
        for path in (self.root / "export").rglob("*"):
            if path.is_file():
                self.assertNotIn("omit-this", path.read_text(encoding="utf-8"))
        events, issues = self.read()
        self.assertFalse(issues)
        attachments = events[0]["data"]["attachments"]
        self.assertEqual(attachments, events[1]["data"]["output"]["rows"])
        self.assertEqual(attachments, events[2]["data"]["output"])
        self.assertEqual(len(attachments), 6)
        self.assertTrue(all(item["binary_omitted"] for item in attachments))
        self.assertEqual(attachments[4]["url"], "https://example.org/ref")
        self.assertEqual(attachments[5]["path"], "figure.png")
        self.assertEqual(attachments[5]["file_id"], "id")

    def test_tool_values_are_not_truthiness_filters_or_commands(self):
        values = [False, 0, None, [], {}, ["alpha", 0, False], "data:literal", "echo inert"]
        self.codex.write_bytes(b"".join(line(result(value)) for value in values))
        events, issues = self.read()
        self.assertFalse(issues)
        self.assertEqual(json.dumps([e["data"]["output"] for e in events]), json.dumps(values))

    def test_invalid_nested_arguments_do_not_abort_the_next_call(self):
        def call(arguments):
            return line({"type": "response_item", "payload": {
                "type": "function_call", "arguments": arguments,
            }})

        self.codex.write_bytes(
            call('{"x":"\\ud800"}') + call("[NaN]") + call("[" * 2000 + "]" * 2000) +
            call("not JSON") + call('{"value":false}') + line(result('{"x":"\\ud800"}'))
        )
        events, issues = self.read()
        self.assertEqual(issues, [(i, "invalid_event_shape") for i in (1, 2, 3)])
        self.assertEqual([e["data"]["input"] for e in events[:2]], ["not JSON", {"value": False}])
        self.assertEqual(events[2]["data"]["output"], '{"x":"\\ud800"}')
        markdown.render(events, Path("events.jsonl")).encode("utf-8")

    def test_time_extremes_preserve_the_original_display_and_skip_when_filtering(self):
        stamp = "9999-12-31T23:59:59-09:00"
        self.codex.write_bytes(line(dict(message("a"), timestamp=stamp)) +
                               line(dict(message("b"), timestamp="2028-01-01T00:00:00Z")))
        events, issues = self.read()
        self.assertFalse(issues)
        self.assertIn(stamp, markdown.render(events, Path("events.jsonl"), tz_name="UTC"))
        events, issues = self.read(since=reader.instant("2027-01-01T00:00:00Z"))
        self.assertEqual(issues, [(1, "missing_or_invalid_timestamp")])
        self.assertEqual([e["data"]["text"] for e in events], ["b"])

    def test_bad_paseo_metadata_does_not_block_valid_links(self):
        self.codex.write_bytes(line(message("test")))
        root = self.homes["paseo"] / "agents"
        root.mkdir(parents=True)
        for n, raw in enumerate([
            b'{"id":"\\ud800"}', b"[" * 2000 + b"]" * 2000,
            line({"id": "agent", "title": {"type": "image", "data": "omit-this"}}),
            line({"id": "good", "provider": "codex", "persistence": {"sessionId": "demo"}}),
        ]):
            (root / f"{n}.json").write_bytes(raw)
        inventory = reader.discover(self.homes)
        self.assertEqual([i["status"] for i in inventory["issues"]], ["invalid_paseo_metadata"] * 3)
        self.assertEqual(inventory["sessions"][0]["paseo"][0]["agent_id"], "good")
        self.assertNotIn("omit-this", json.dumps(inventory))

    def test_nested_metadata_cannot_bypass_media_filtering(self):
        private = {"type": "image", "data": "omit-this"}
        call = {"type": "custom_tool_call", "name": "share", "input": "hello"}
        self.codex.write_bytes(
            line(dict(message("a"), timestamp=private)) +
            line(dict(message("b"), payload=dict(message("b")["payload"], id=private))) +
            line({"type": "response_item", "payload": dict(call, call_id=private)}) +
            line(message("c"))
        )
        self.claude.write_bytes(
            line({"type": "user", "sessionId": private, "message": {"content": "x"}}) +
            line({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": private}, text("y"),
                {"type": "tool_result", "is_error": private},
            ]}})
        )
        events, issues = self.read()
        self.assertEqual([e["data"]["text"] for e in events], ["c", "y"])
        self.assertEqual(issues, [(n, "invalid_event_shape") for n in (1, 2, 3, 1, 2)])
        self.assertNotIn("omit-this", json.dumps(events))

    def test_invalid_payload_fields_are_reported_without_affecting_standalone_use(self):
        self.codex.write_bytes(
            line({"type": "response_item", "payload": {"type": []}}) +
            line({"type": "response_item", "payload": {"type": "message", "role": {}}}) +
            line(message("visible"))
        )
        events, issues = self.read()
        self.assertEqual(issues, [(1, "invalid_event_shape"), (2, "invalid_event_shape")])
        self.assertEqual(events[0]["data"], reader.text_content("visible"))
        self.assertEqual(list(reader.normalize("codex", message([text({}), text("ok")]))),
                         [("user_input", {"text": "ok"}, None)])

    def test_exact_depth_boundary(self):
        def nested(n):
            return b"[" * n + b"0" + b"]" * n
        base = line(result("nested"))
        self.codex.write_bytes(b"".join(
            base.replace(b'"nested"', nested(depth)) for depth in (126, 127)
        ))
        events, issues = self.read()
        self.assertEqual(len(events), 1)
        self.assertEqual(issues, [(2, "invalid_json_record")])
        markdown.render(events, Path("events.jsonl")).encode("utf-8")
