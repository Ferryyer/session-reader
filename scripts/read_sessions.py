#!/usr/bin/env python3
"""Read-only local agent transcript discovery and normalization. No third-party deps."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys

UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.I)
OMIT = object()
MEDIA = {"image", "input_image", "image_url", "audio", "input_audio", "document"}
PRIVATE_BLOCKS = {"thinking", "redacted_thinking", "reasoning"}


def instant(value):
    """Parse an ISO-8601 timestamp with timezone and convert it to UTC."""
    normalized = re.sub(r"(\.\d{6})\d+", r"\1", value.strip())
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    result = datetime.fromisoformat(normalized)
    if result.tzinfo is None:
        raise ValueError("timestamp must include timezone, e.g. +08:00")
    return result.astimezone(timezone.utc)


def clean(value):
    """Exclude typed reasoning and binary media, without rewriting ordinary tool text."""
    if isinstance(value, dict):
        typ = value.get("type")
        if isinstance(typ, str) and typ in PRIVATE_BLOCKS:
            return OMIT
        if isinstance(typ, str) and typ in MEDIA:
            refs = {k: v for k, v in value.items() if k in ("path", "file_id", "mime_type")}
            url = value.get("url") or value.get("image_url")
            if isinstance(url, str) and not url.startswith("data:"):
                refs["url"] = url
            return {"type": typ, "binary_omitted": True, **refs}
        out = {}
        for k, v in value.items():
            item = clean(v)
            if item is not OMIT:
                out[k] = item
        return out
    if isinstance(value, list):
        return [item for v in value if (item := clean(v)) is not OMIT]
    return value


def text_content(content):
    if isinstance(content, str):
        return {"text": content}
    if not isinstance(content, list):
        return None
    texts, attachments = [], []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") in ("text", "input_text", "output_text"):
            texts.append(block.get("text", ""))
        elif block.get("type") in MEDIA:
            attachments.append(clean(block))
    if not texts and not attachments:
        return None
    out = {"text": "\n".join(texts)}
    if attachments:
        out["attachments"] = attachments
    return out


def tool_content(value):
    result = clean(value)
    return None if result is OMIT else result


def rows(path, size, issues):
    with path.open("rb") as stream:
        line_no = 0
        while stream.tell() < size:
            start = stream.tell()
            raw = stream.readline(size - start)
            line_no += 1
            if not raw.endswith(b"\n"):
                issues.append({"path": str(path), "line": line_no, "status": "incomplete_tail"})
                break
            try:
                value = json.loads(raw)
                if not isinstance(value, dict):
                    raise ValueError("record is not an object")
            except (ValueError, UnicodeError):
                issues.append({"path": str(path), "line": line_no, "status": "invalid_json_record"})
                continue
            yield line_no, start, stream.tell(), value


def discover(homes, *, source="all"):
    sessions, issues = [], []
    for provider, folders in (("codex", ("sessions", "archived_sessions")), ("claude", ("projects",))):
        if source not in ("all", "paseo", provider):
            continue
        for folder in folders:
            for path in sorted((homes[provider] / folder).rglob("*.jsonl")):
                try:
                    stat = path.stat()
                    match = UUID.search(path.stem)
                    sid = match.group() if provider == "codex" and match else path.stem
                    sessions.append({"provider": provider, "session_id": sid, "path": str(path),
                                     "size_bytes": stat.st_size, "archived": folder == "archived_sessions" if provider == "codex" else None,
                                     "modified_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
                                     "status": "available", "paseo": []})
                except OSError as exc:
                    issues.append({"path": str(path), "status": "stat_failed", "error": type(exc).__name__})
    by_id = {}
    for session in sessions:
        by_id.setdefault((session["provider"], session["session_id"]), []).append(session)
    missing = []
    for path in sorted((homes["paseo"] / "agents").rglob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            persistence = record.get("persistence") or {}
            provider = persistence.get("provider") or record.get("provider")
            candidates = [persistence.get("sessionId"), persistence.get("nativeHandle")]
            candidates = [x for x in candidates if isinstance(x, str)]
            link = {"agent_id": record.get("id", path.stem), "title": record.get("title"),
                    "cwd": record.get("cwd"), "metadata_path": str(path)}
            if not isinstance(link["agent_id"], str) or not isinstance(provider, (str, type(None))):
                raise ValueError("invalid Paseo identity")
            matched = []
            for sid in candidates:
                for session in by_id.get((provider, sid), []):
                    if session not in matched:
                        matched.append(session)
            if matched:
                for session in matched:
                    session["paseo"].append(link)
            else:
                missing.append({"provider": provider, "session_id": candidates[0] if candidates else None,
                                "status": "missing_transcript", "paseo": [link]})
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            issues.append({"path": str(path), "status": "invalid_paseo_metadata", "error": type(exc).__name__})
    sources = {key: {"root": str(root), "exists": root.is_dir()} for key, root in homes.items()}
    sources["multica"] = {"status": "not_configured", "reason": "Remote adapter not implemented; deployment access not configured."}
    return {"schema_version": 1, "sources": sources, "sessions": sessions, "missing": missing, "issues": issues}


def normalize(provider, row):
    if provider == "codex":
        if row.get("type") != "response_item":
            return
        item = row.get("payload") or {}
        typ = item.get("type")
        if typ == "message" and item.get("role") in ("user", "assistant"):
            data = text_content(item.get("content"))
            if data is not None:
                yield ("user_input" if item["role"] == "user" else "assistant_output"), data, item.get("id")
        elif typ in ("function_call", "custom_tool_call"):
            value = item.get("arguments", item.get("input"))
            if typ == "function_call" and isinstance(value, str):
                try:
                    value = json.loads(value)
                except ValueError:
                    pass
            yield "tool_call", {"name": item.get("name"), "namespace": item.get("namespace"),
                                "call_id": item.get("call_id"), "input": tool_content(value)}, item.get("id")
        elif typ in ("function_call_output", "custom_tool_call_output"):
            yield "tool_result", {"call_id": item.get("call_id"), "name": item.get("name"),
                                  "output": tool_content(item.get("output"))}, item.get("id")
    elif provider == "claude" and row.get("type") in ("user", "assistant"):
        role = row["type"]
        message = row.get("message") or {}
        content = message.get("content", [])
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
        if not isinstance(blocks, list):
            return
        for block in blocks:
            if not isinstance(block, dict):
                continue
            typ = block.get("type")
            if typ == "tool_use":
                yield "tool_call", {"name": block.get("name"), "call_id": block.get("id"),
                                    "input": tool_content(block.get("input"))}, row.get("uuid")
            elif typ == "tool_result":
                yield "tool_result", {"call_id": block.get("tool_use_id"), "output": tool_content(block.get("content")),
                                      "is_error": block.get("is_error", False)}, row.get("uuid")
            elif typ in ("text", "input_text", "output_text") or typ in MEDIA:
                data = text_content([block])
                if data is not None:
                    yield ("user_input" if role == "user" else "assistant_output"), data, row.get("uuid")


def selected(session, args):
    if args.source == "paseo" and not session.get("paseo"):
        return False
    if args.source not in ("all", "paseo") and session["provider"] != args.source:
        return False
    ids = {session["session_id"], *(x["agent_id"] for x in session.get("paseo", []))}
    return not args.session or bool(ids.intersection(args.session))


def select_inventory(inventory, source, sessions):
    """Restrict both extracted events and the index saved alongside them."""
    if source == "all" and not sessions:
        return inventory
    inventory = dict(inventory)
    selection = argparse.Namespace(source=source, session=set(sessions or ()))
    providers = {"multica"}
    for key in ("sessions", "missing"):
        matches = []
        for item in inventory[key]:
            if not selected(item, selection):
                continue
            links = item["paseo"]
            if sessions and item["session_id"] not in selection.session:
                links = [link for link in links if link["agent_id"] in selection.session]
            if links:
                providers.add("paseo")
            providers.add(item["provider"])
            matches.append({**item, "paseo": links})
        inventory[key] = matches
    inventory["sources"] = {k: v for k, v in inventory["sources"].items() if k in providers}
    # Discovery failures may not have a session ID. Keep counts without saving
    # paths from unrelated sessions or malformed agent files.
    counts = Counter()
    for issue in inventory["issues"]:
        counts[issue["status"]] += issue.get("count", 1)
    inventory["issues"] = [{"status": status, "count": n} for status, n in counts.items()]
    return inventory


def extract(inventory, args, out):
    inventory = select_inventory(inventory, args.source, args.session)
    counts, issues, seen = Counter(), list(inventory["issues"]), set()
    limit_reached = False
    sessions, missing = inventory["sessions"], inventory["missing"]
    for session in sessions:
        path = Path(session["path"])
        try:
            for line, start, end, row in rows(path, session["size_bytes"], issues):
                timestamp = row.get("timestamp")
                for index, (kind, data, native_id) in enumerate(normalize(session["provider"], row)):
                    if args.since or args.until:
                        try:
                            when = instant(timestamp)
                        except (ValueError, TypeError, AttributeError):
                            issues.append({"path": str(path), "line": line, "status": "missing_or_invalid_timestamp"})
                            break
                        if (args.since and when < args.since) or (args.until and when >= args.until):
                            continue
                    identity = [session["provider"], session["session_id"], native_id or line, index,
                                kind, timestamp, data]
                    event_id = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                    if event_id in seen:
                        continue
                    if args.limit and sum(counts.values()) >= args.limit:
                        limit_reached = True
                        break
                    seen.add(event_id)
                    event = {"schema_version": 1, "event_id": event_id, "provider": session["provider"],
                             "session_id": session["session_id"], "native_session_id": row.get("sessionId", session["session_id"]),
                             "timestamp": timestamp, "kind": kind, "data": data,
                             "paseo": session["paseo"], "provenance": {"path": str(path), "line": line,
                             "byte_start": start, "byte_end": end, "snapshot_size_bytes": session["size_bytes"],
                             "record_id": native_id, "block_index": index, "archived": session["archived"]}}
                    out.write(json.dumps(event, ensure_ascii=False) + "\n")
                    counts[kind] += 1
                if limit_reached:
                    break
        except OSError as exc:
            issues.append({"path": str(path), "status": "read_failed", "error": type(exc).__name__})
        if limit_reached:
            break
    return {"counts": dict(counts), "events": sum(counts.values()), "selected_transcripts": len(sessions),
            "limit_reached": limit_reached, "missing": missing, "issues": issues,
            "multica": inventory["sources"]["multica"]}


def main():
    """CLI entry point for discovering and reading local agent transcripts."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  session-reader list --output ./inventory.json\n"
            "  session-reader read --session SESSION_ID --output ./events.jsonl\n"
            "  session-reader read --since 2026-11-09T00:00:00+08:00 --until 2026-11-16T00:00:00+08:00 --output ./events.jsonl\n\n"
            "exit codes:\n"
            "  0  success (or list completed)\n"
            "  1  invalid path, I/O error, or refusal to overwrite existing output\n"
            "  2  read completed with 0 matching events"
        ),
    )
    parser.add_argument("command", choices=("list", "read"), help="list discovered sessions or read normalized events")
    parser.add_argument(
        "--source",
        choices=("all", "codex", "claude", "paseo"),
        default="all",
        help="filter by transcript source (default: all)",
    )
    parser.add_argument(
        "--session",
        action="append",
        default=[],
        help="session ID or Paseo agent ID to read (repeatable)",
    )
    parser.add_argument(
        "--since",
        type=instant,
        help="inclusive lower bound ISO-8601 timestamp with timezone (e.g. 2026-11-09T00:00:00+08:00)",
    )
    parser.add_argument(
        "--until",
        type=instant,
        help="exclusive upper bound ISO-8601 timestamp with timezone",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="maximum number of events to emit; 0 means unlimited (default: 0)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="new output file path outside source directories (created with mode 0600; defaults to stdout)",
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
    if args.limit < 0 or (args.since and args.until and args.since >= args.until):
        parser.error("limit must be nonnegative; since must be earlier than until")
    if args.command == "read" and not (args.session or args.since):
        parser.error("read requires --session or --since")
    homes = {key: getattr(args, key + "_home").expanduser().resolve() for key in ("codex", "claude", "paseo")}
    if args.output:
        output = args.output.expanduser().resolve()
        if any(output == root or root in output.parents for root in homes.values()):
            parser.error("output must be outside all source directories")
    inventory = discover(homes, source=args.source)
    out = sys.stdout
    try:
        if args.output:
            output.parent.mkdir(parents=True, exist_ok=True)
            out = os.fdopen(os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8")
        if args.command == "list":
            inventory = select_inventory(inventory, args.source, args.session)
            json.dump(inventory, out, ensure_ascii=False, indent=2)
            out.write("\n")
            summary = {"transcripts": len(inventory["sessions"]), "missing": len(inventory["missing"]),
                       "issues": inventory["issues"], "multica": inventory["sources"]["multica"]}
        else:
            summary = extract(inventory, args, out)
        print(json.dumps(summary, ensure_ascii=False), file=sys.stderr)
        return 0 if args.command == "list" or summary["events"] else 2
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    finally:
        if out is not sys.stdout:
            out.close()


if __name__ == "__main__":
    raise SystemExit(main())
