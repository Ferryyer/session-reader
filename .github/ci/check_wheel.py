"""Run all four installed entry points against an isolated synthetic session."""

import hashlib
import json
import os
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
from importlib.metadata import distribution
from pathlib import Path

import session_reader


def check_release_files(dist):
    root = Path(__file__).resolve().parents[2] / "dist"
    (sdist,) = root.glob("*.tar.gz")
    (wheel,) = root.glob("*.whl")
    checksums = "".join(
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"
        for path in (wheel, sdist)
    )
    assert (root / "SHA256SUMS").read_bytes() == checksums.encode("ascii")
    with tarfile.open(sdist) as archive:
        for item in archive:
            assert item.uid == item.gid == 0 and not item.uname and not item.gname, item.name
            assert item.isfile() or item.isdir()
            path = Path(item.name)
            if item.isfile() and path.parent.name == "scripts" and path.suffix == ".py":
                installed = Path(dist.locate_file("session_reader")) / path.name
                assert archive.extractfile(item).read() == installed.read_bytes(), item.name


def main():
    dist = distribution("session-reader")
    plugin = Path(__file__).resolve().parents[2] / ".claude-plugin" / "plugin.json"
    assert dist.version == session_reader.__version__ == json.loads(plugin.read_text())["version"]
    assert dist.metadata["License-Expression"] == "MIT"
    check_release_files(dist)
    assert not dist.requires
    assert any(str(f).endswith(".dist-info/licenses/LICENSE") for f in dist.files)

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        env = dict(os.environ, PYTHONUTF8="1")
        for key in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "PASEO_HOME"):
            env[key] = str(root / key)
        env.pop("PYTHONPATH", None)

        def run(tool, *args, expected=0):
            name = tool + (".exe" if os.name == "nt" else "")
            command = Path(sysconfig.get_path("scripts")) / name
            result = subprocess.run(
                [command, *args], env=env, cwd=root, capture_output=True, encoding="utf-8",
                check=False,  # Some CLI checks deliberately expect a nonzero status.
            )
            assert result.returncode == expected, (tool, result.returncode, result.stderr)
            return result.stdout

        logs = root / "CODEX_HOME" / "sessions"
        logs.mkdir(parents=True)
        row = {
            "type": "response_item",
            "payload": {"type": "message", "role": "assistant", "content": "Demo answer"},
        }
        (logs / "demo.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
        listing = json.loads(run("session-reader", "list", "--source", "codex"))
        assert listing["sessions"][0]["session_id"] == "demo"
        run("session-export", "out", "--session", "demo", "--lang", "en")
        events = root / "out" / "sessions" / "codex-demo" / "events.jsonl"
        event = json.loads(events.read_text(encoding="utf-8"))
        assert event["data"]["text"] == "Demo answer"
        run("session-render", events, "rendered.md", "--lang", "en")
        assert "Demo answer" in (root / "rendered.md").read_text(encoding="utf-8")
        edit = {"event_id": event["event_id"], "before": "Demo answer", "after": "Reviewed"}
        (root / "edits.jsonl").write_text(json.dumps(edit) + "\n", encoding="utf-8")
        run("session-clean", events, "edits.jsonl", "clean.md")
        cleaned = (root / "clean.md").read_text(encoding="utf-8")
        assert "Reviewed" in cleaned and "Demo answer" not in cleaned
        run("session-render", events, "clean.md", expected=1)
        assert (root / "clean.md").read_text(encoding="utf-8") == cleaned
        mixed = {"type": "response_item", "payload": {
            "type": "message", "role": "user", "content": [
                {"type": "text", "text": []},
                {"type": "image", "url": " DaTa:application/octet-stream,omit-this"},
                {"type": "text", "text": "kept"},
            ],
        }}
        (logs / "mixed.jsonl").write_bytes(
            b"bad line\n" + (json.dumps(mixed) + "\n" + json.dumps(row) + "\n").encode()
        )
        run("session-export", "mixed-out", "--session", "mixed", "--lang", "en")
        folder = root / "mixed-out" / "sessions" / "codex-mixed"
        summary = json.loads((folder / "read-summary.json").read_text(encoding="utf-8"))
        assert summary["events"] == 2
        assert [issue["status"] for issue in summary["issues"]] == [
            "invalid_json_record", "invalid_event_shape",
        ]
        for name in ("events.jsonl", "01-expanded.md"):
            output = (folder / name).read_text(encoding="utf-8")
            assert "kept" in output and "Demo answer" in output and "omit-this" not in output
        if sys.version_info >= (3, 14):
            from compression import zstd
            packed = zstd.compress((json.dumps(row) + "\n").encode())
            archived = root / "CODEX_HOME" / "archived_sessions"
            archived.mkdir()
            archive = archived / "cold.jsonl.zst"
            archive.write_bytes(packed)
            run("session-export", "cold-out", "--rollout", "cold", "--lang", "en")
            folder = root / "cold-out" / "sessions" / "codex-cold"
            cold = json.loads((folder / "events.jsonl").read_text(encoding="utf-8"))
            assert cold["data"] == event["data"]
            assert cold["provenance"]["byte_space"] == "decompressed"
            assert cold["provenance"]["snapshot_size_bytes"] == len(packed)
            assert "decompressed line 1" in (folder / "01-expanded.md").read_text(encoding="utf-8")
            assert archive.read_bytes() == packed
        print(f"session-reader {dist.version}: verified all four installed commands")


if __name__ == "__main__":
    main()
