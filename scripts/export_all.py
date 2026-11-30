#!/usr/bin/env python3
"""Export all local sessions, including unarchived sessions, without summarizing."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys

try:
    from . import read_sessions as reader
    from . import render_markdown as markdown
except ImportError:
    import read_sessions as reader
    import render_markdown as markdown


def export(root, homes, mask_contact=False, tz_name=None, lang="zh"):
    """Discover all local sessions and export normalized JSONL + expanded Markdown."""
    markdown.resolve_tz(tz_name)
    root = root.expanduser().resolve()
    if any(root == p or p in root.parents for p in homes.values()):
        raise ValueError("output must be outside source directories")
    root.mkdir(parents=True, exist_ok=False)
    root.chmod(0o700)

    def save(path, value):
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        path.chmod(0o600)

    inventory = reader.discover(homes)
    inventory["snapshot_at"] = datetime.now(timezone.utc).isoformat()
    save(root / "inventory.json", inventory)

    titles = {}
    for path in sorted(homes["codex"].glob("state_*.sqlite"), reverse=True):
        try:
            with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as conn:
                for sid, title in conn.execute("select id,title from threads"):
                    if title:
                        titles.setdefault(sid, title)
        except sqlite3.Error:
            continue

    groups = defaultdict(list)
    for item in inventory["sessions"]:
        groups[(item["provider"], item["session_id"])].append(item)

    manifest, counts = [], Counter()
    for number, ((provider, sid), items) in enumerate(groups.items(), 1):
        folder = root / "sessions" / f"{provider}-{sid}"
        folder.mkdir(parents=True)
        (root / "sessions").chmod(0o700)
        folder.chmod(0o700)
        args = argparse.Namespace(source=provider, session=[sid], since=None, until=None, limit=0)
        events_path = folder / "events.jsonl"
        md_path = folder / "01-expanded.md"
        with events_path.open("x", encoding="utf-8") as out:
            result = reader.extract({**inventory, "sessions": items, "missing": [], "issues": []}, args, out)
        events_path.chmod(0o600)
        save(folder / "read-summary.json", result)
        with events_path.open(encoding="utf-8") as source, md_path.open("x", encoding="utf-8") as out:
            for chunk in markdown.iter_render(
                (json.loads(row) for row in source),
                events_path,
                mask_contact=mask_contact,
                event_count=result["events"],
                tz_name=tz_name,
                lang=lang,
            ):
                out.write(chunk + "\n")
        md_path.chmod(0o600)
        counts.update(result["counts"])
        record = dict(
            number=number,
            provider=provider,
            session_id=sid,
            title=titles.get(sid) or sid,
            events=result["events"],
            counts=result["counts"],
            folder=str(folder),
            source_files=[x["path"] for x in items],
            archived=all(x["archived"] for x in items) if provider == "codex" else None,
            snapshot_sizes={x["path"]: x["size_bytes"] for x in items},
            issues=result["issues"],
        )
        manifest.append(record)
        save(root / "manifest.json", manifest)
        print(json.dumps(dict(number=number, total=len(groups), events=result["events"])), flush=True)

    growing = []
    for item in inventory["sessions"]:
        try:
            now = Path(item["path"]).stat().st_size
            if now > item["size_bytes"]:
                growing.append(dict(path=item["path"], snapshot_size=item["size_bytes"], current_size=now))
        except OSError:
            pass

    result = dict(
        snapshot_at=inventory["snapshot_at"],
        sessions=len(manifest),
        events=sum(counts.values()),
        counts=dict(counts),
        providers=dict(Counter(x["provider"] for x in manifest)),
        codex_unarchived=sum(x["provider"] == "codex" and not x["archived"] for x in manifest),
        codex_archived=sum(x["provider"] == "codex" and x["archived"] for x in manifest),
        issues=[x for x in manifest if x["issues"]],
        discovery_issues=inventory["issues"],
        growing_since_snapshot=growing,
        missing=inventory["missing"],
        multica=inventory["sources"]["multica"],
    )
    save(root / "run-summary.json", result)
    return result


def main():
    """CLI entry point for exporting all discovered local transcripts."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  session-export ~/Documents/session-reader/2026-11-30\n"
            "  session-export ./export-run --lang en --tz UTC"
        ),
    )
    parser.add_argument(
        "output",
        type=Path,
        help="new output directory outside source directories (must not already exist)",
    )
    parser.add_argument(
        "--mask-contact",
        action="store_true",
        help="mask email addresses and short device-code patterns in Markdown exports",
    )
    parser.add_argument(
        "--tz",
        default=None,
        help="IANA timezone for Markdown display timestamps (default: local system timezone)",
    )
    parser.add_argument(
        "--lang",
        choices=("zh", "en"),
        default="zh",
        help="Markdown heading and label language (default: zh)",
    )
    for key, env, default in (
        ("codex", "CODEX_HOME", "~/.codex"),
        ("claude", "CLAUDE_CONFIG_DIR", "~/.claude"),
        ("paseo", "PASEO_HOME", "~/.paseo"),
    ):
        parser.add_argument(
            f"--{key}-home",
            type=Path,
            default=Path(os.environ.get(env, default)).expanduser(),
            help=f"override {key} home directory (env: {env}, default: {default})",
        )
    args = parser.parse_args()
    os.umask(0o077)
    homes = {
        key: getattr(args, f"{key}_home").expanduser().resolve()
        for key in ("codex", "claude", "paseo")
    }
    try:
        result = export(
            args.output,
            homes,
            mask_contact=args.mask_contact,
            tz_name=args.tz,
            lang=args.lang,
        )
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
