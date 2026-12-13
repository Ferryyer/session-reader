#!/usr/bin/env python3
"""Export all or selected local sessions as JSONL and traceable Markdown."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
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


select_inventory = reader.select_inventory


def new_file(path):
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                     "w", encoding="utf-8")


def export(root, homes, mask_contact=False, tz_name=None, lang="zh", *,
           source="all", sessions=(), rollouts=()):
    """Export matching native transcripts together, including archived copies."""
    if rollouts and (sessions or source == "claude"):
        raise ValueError("Select Codex rollouts separately from session or Claude filters")
    markdown.resolve_tz(tz_name)
    root = root.expanduser().resolve()
    homes = {key: path.expanduser().resolve() for key, path in homes.items()}
    if any(root == p or p in root.parents for p in homes.values()):
        raise ValueError("output must be outside source directories")
    root.mkdir(mode=0o700, parents=True, exist_ok=False)

    def save(path, value):
        with new_file(path) as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)

    discovered = reader.discover(homes, source="codex" if rollouts else source)
    inventory = select_inventory(discovered, source, sessions, rollouts)
    inventory["snapshot_at"] = datetime.now(timezone.utc).isoformat()
    save(root / "inventory.json", inventory)

    titles = {}
    codex_ids = {s["thread_id"] for s in inventory["sessions"] if s["provider"] == "codex"}
    if codex_ids:
        for path in sorted(homes["codex"].glob("state_*.sqlite"), reverse=True):
            try:
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
                    if sessions or rollouts:
                        for sid in codex_ids - titles.keys():
                            row = conn.execute("select title from threads where id = ?", (sid,)).fetchone()
                            if row and row[0]:
                                titles[sid] = row[0]
                    else:
                        for sid, title in conn.execute("select id,title from threads"):
                            if title and sid in codex_ids:
                                titles.setdefault(sid, title)
            except sqlite3.Error:
                continue

    groups = defaultdict(list)
    for item in inventory["sessions"]:
        groups[(item["provider"], item["session_id"])].append(item)

    manifest, counts = [], Counter()
    if groups:
        (root / "sessions").mkdir(mode=0o700)
    for number, ((provider, sid), items) in enumerate(groups.items(), 1):
        thread = items[0].get("thread_id", sid)
        if any(item.get("thread_id", sid) != thread for item in items):
            raise ValueError("A Codex rollout ID maps to conflicting thread IDs")
        folder = root / "sessions" / f"{provider}-{sid}"
        folder.mkdir(mode=0o700)
        args = argparse.Namespace(source=provider, session=[sid], since=None, until=None, limit=0)
        events_path = folder / "events.jsonl"
        md_path = folder / "01-expanded.md"
        with new_file(events_path) as out:
            result = reader.extract({**inventory, "sessions": items, "missing": [], "issues": []}, args, out)
        save(folder / "read-summary.json", result)
        with events_path.open(encoding="utf-8") as events, new_file(md_path) as out:
            for chunk in markdown.iter_render(
                (json.loads(row) for row in events),
                events_path,
                mask_contact=mask_contact,
                event_count=result["events"],
                tz_name=tz_name,
                lang=lang,
            ):
                out.write(chunk + "\n")
        counts.update(result["counts"])
        record = dict(
            number=number,
            provider=provider,
            session_id=sid,
            title=titles.get(thread, sid) if provider == "codex" else sid,
            events=result["events"],
            counts=result["counts"],
            folder=str(folder),
            source_files=[x["path"] for x in items],
            archived=all(x["archived"] for x in items) if provider == "codex" else None,
            snapshot_sizes={x["path"]: x["size_bytes"] for x in items},
            issues=result["issues"],
        )
        if provider == "codex":
            record.update(thread_id=thread, rollout_id=sid)
        manifest.append(record)
        print(json.dumps(dict(number=number, total=len(groups), events=result["events"])), flush=True)

    save(root / "manifest.json", manifest)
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
    if sessions:
        unmatched = set(sessions)
        for item in inventory["sessions"]:
            unmatched.difference_update(reader.native_ids(item))
            unmatched.difference_update(link["agent_id"] for link in item["paseo"])
        result["unmatched_session_ids"] = sorted(unmatched)
    if rollouts:
        found = {item["rollout_id"] for item in inventory["sessions"]}
        result["unmatched_rollout_ids"] = sorted(set(rollouts) - found)
    save(root / "run-summary.json", result)
    return result


def main():
    """CLI entry point for exporting local transcripts."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  session-export ~/Documents/session-reader/2026-11-30\n"
            "  session-export ./export-run --lang en --tz UTC\n"
            "  session-export ./selected --source codex --session SESSION_ID\n\n"
            "Codex .jsonl.zst reads require Python 3.14+ with compression.zstd.\n"
            "An unreadable input or Zstandard error leaves a partial export and exits 1.\n"
            "A filtered export with no matching transcript writes an empty manifest and exits 2."
        ),
    )
    parser.add_argument(
        "output",
        type=Path,
        help="new output directory outside source directories (must not already exist)",
    )
    parser.add_argument(
        "--source",
        choices=("all", "codex", "claude", "paseo"),
        default="all",
        help="restrict export to a provider or to Paseo-linked sessions",
    )
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--session",
        action="append",
        default=[],
        help="thread ID (all versions), transcript ID or Paseo agent ID (repeatable)",
    )
    selection.add_argument(
        "--rollout", action="append", default=[],
        help="exact physical Codex rollout ID, excluding other versions (repeatable)",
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
    if args.rollout and args.source == "claude":
        parser.error("--rollout selects Codex files")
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
            source=args.source,
            sessions=args.session,
            rollouts=args.rollout,
        )
        print(json.dumps(result, ensure_ascii=False))
        if any(reader.has_read_error(item["issues"]) for item in result["issues"]):
            return 1
        if (args.session or args.rollout or args.source != "all") and not result["sessions"]:
            return 2
        return 0
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
