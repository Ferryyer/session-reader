"""Run all four installed entry points against an isolated synthetic session."""

import json
import os
import subprocess
import sysconfig
import tempfile
from importlib.metadata import distribution
from pathlib import Path

import session_reader


def main():
    dist = distribution("session-reader")
    plugin = Path(__file__).resolve().parents[2] / ".claude-plugin" / "plugin.json"
    assert dist.version == session_reader.__version__ == json.loads(plugin.read_text())["version"]
    assert dist.metadata["License-Expression"] == "MIT"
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
                [command, *args], env=env, cwd=root, capture_output=True, encoding="utf-8"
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
        print(f"session-reader {dist.version}: verified all four installed commands")


if __name__ == "__main__":
    main()
