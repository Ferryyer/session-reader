#!/usr/bin/env python3
"""Read-only local agent transcript discovery and normalization. No third-party deps."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import stat
import sys

UUID_TEXT = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
UUID = re.compile(UUID_TEXT + "$", re.I)
ROLLOUT = re.compile(
    r"rollout-(?P<stamp>\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2})-"
    rf"(?P<thread>{UUID_TEXT})(?:_(?P<rollout>{UUID_TEXT}))?",
    re.I,
)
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
    try:
        return result.astimezone(timezone.utc)
    except OverflowError as exc:
        raise ValueError("timestamp out of UTC range") from exc


# Leave headroom for wrappers, recursive cleaning and JSON output on Python 3.9+.
MAX_JSON_DEPTH = 128
SURROGATE = re.compile(r"[\ud800-\udfff]")
DATA_URI = re.compile(r"^[\s\ufeff]*data\s*:", re.I)


def validate_json(value, depth=0):
    """Require finite numbers, valid Unicode and a bounded tree before processing."""
    if isinstance(value, str):
        if not value.isascii() and SURROGATE.search(value):
            raise ValueError("unpaired surrogate")
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite number")
    elif isinstance(value, (dict, list)):
        if depth >= MAX_JSON_DEPTH:
            raise ValueError("too many nested containers")
        if isinstance(value, dict):
            for key, child in value.items():
                validate_json(key)
                validate_json(child, depth + 1)
        else:
            for child in value:
                validate_json(child, depth + 1)


def checked_json(raw):
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8-sig")
    value = json.loads(raw)
    validate_json(value)
    return value


def block_type(value):
    typ = value.get("type")
    return typ.strip().casefold() if isinstance(typ, str) else None


def is_reference(value):
    return (isinstance(value, str) and value.isprintable() and bool(value.strip())
            and not DATA_URI.match(value))


def clean(value):
    """Exclude typed reasoning and binary media, without rewriting ordinary tool text."""
    if isinstance(value, dict):
        typ = block_type(value)
        if typ in PRIVATE_BLOCKS:
            return OMIT
        if typ in MEDIA:
            refs = {k: v for k, v in value.items()
                    if k in ("path", "file_id", "mime_type") and is_reference(v)}
            url = value.get("url") or value.get("image_url")
            if is_reference(url):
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


TEXT_BLOCKS = ("text", "input_text", "output_text")


def message_blocks(content, invalid):
    if isinstance(content, str):
        yield {"type": "text", "text": content}
        return
    if not isinstance(content, list):
        invalid()
        return
    for block in content:
        if not isinstance(block, dict) or not isinstance(block.get("type"), str):
            invalid()
            continue
        if block["type"] in TEXT_BLOCKS and not isinstance(block.get("text"), str):
            invalid()
            continue
        yield block


def ignore_invalid():
    """Allow standalone normalization without a file-level issue collector."""


def text_content(content, invalid=ignore_invalid):
    texts, attachments = [], []
    for block in message_blocks(content, invalid):
        if block["type"] in TEXT_BLOCKS:
            texts.append(block["text"])
        elif block_type(block) in MEDIA:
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


# Bound each decompressed record as well as total physical bytes read.
MAX_ZSTD_LINE = 64 * 1024 * 1024
READ_ERRORS = {"read_failed", "zstd_unavailable", "zstd_truncated", "zstd_invalid",
               "zstd_record_too_large"}


def zstd_module():
    if sys.version_info >= (3, 14):
        try:
            from compression import zstd
            return zstd
        except ImportError:
            pass  # CPython builds can omit the optional compression module.
    return None


class Snapshot(io.RawIOBase):
    """Limit physical reads, including any read-ahead by a decoder or buffer."""

    def __init__(self, source, size):
        super().__init__()
        self.source = source
        self.remaining = size

    def readable(self):
        return True

    def readinto(self, buffer):
        if not self.remaining or not buffer:
            return 0
        count = self.source.readinto(memoryview(buffer)[:self.remaining])
        if not count:
            raise OSError("source shorter than snapshot")
        self.remaining -= count
        return count


def zstd_line(stream):
    """Return the record and its logical length, draining oversize lines in chunks."""
    chunk = stream.readline(65536)
    if not chunk or (len(chunk) <= MAX_ZSTD_LINE and chunk.endswith(b"\n")):
        return chunk, len(chunk)
    data = bytearray()
    length = 0
    while chunk:
        length += len(chunk)
        if length > MAX_ZSTD_LINE:
            data = None
        else:
            data.extend(chunk)
        if chunk.endswith(b"\n"):
            break
        chunk = stream.readline(65536)
    return data, length


def records(stream, path, issues, *, compressed=False):
    line_no = end = 0
    while True:
        if compressed:
            raw, length = zstd_line(stream)
        else:
            raw = stream.readline()
            length = len(raw)
        if not length:
            return
        start = end
        end += length
        line_no += 1
        if raw is None:
            issues.append({"path": str(path), "line": line_no, "status": "zstd_record_too_large"})
            continue
        if not raw.endswith(b"\n"):
            issues.append({"path": str(path), "line": line_no, "status": "incomplete_tail"})
            return
        try:
            value = checked_json(raw)
            if not isinstance(value, dict):
                raise ValueError("record is not an object")
        except (ValueError, RecursionError):
            issues.append({"path": str(path), "line": line_no, "status": "invalid_json_record"})
            continue
        yield line_no, start, end, value


def rows(path, size, issues):
    compressed = path.name.endswith(".jsonl.zst")
    if compressed:
        zstd = zstd_module()
        if zstd is None:
            issues.append({"path": str(path), "status": "zstd_unavailable",
                           "requires": "Python 3.14+ with compression.zstd"})
            return
    try:
        with path.open("rb", buffering=0) as source, io.BufferedReader(Snapshot(source, size)) as stream:
            if not compressed:
                yield from records(stream, path, issues)
                return
            try:
                with zstd.ZstdFile(stream, "rb") as decoded:
                    yield from records(decoded, path, issues, compressed=True)
            except EOFError:
                issues.append({"path": str(path), "status": "zstd_truncated"})
            except zstd.ZstdError:
                issues.append({"path": str(path), "status": "zstd_invalid"})
    except OSError as exc:
        issues.append({"path": str(path), "status": "read_failed", "error": type(exc).__name__})


def has_read_error(issues):
    return any(issue["status"] in READ_ERRORS for issue in issues)


def transcript_ids(provider, stem):
    """Preserve the filename-based transcript key across Codex thread reverts."""
    if provider != "codex":
        return {"session_id": stem}
    matched = ROLLOUT.fullmatch(stem)
    if matched:
        try:
            datetime.strptime(matched["stamp"], "%Y-%m-%dT%H-%M-%S")
        except ValueError:
            matched = None
    if matched:
        thread = matched["thread"]
        rollout = matched["rollout"] or thread
    else:
        # Also support exported, renamed and pre-canonical log names.
        suffix = UUID.search(stem)
        thread = rollout = suffix.group() if suffix else stem
    return {"session_id": rollout, "rollout_id": rollout, "thread_id": thread}


def native_ids(session):
    return {session["session_id"], session.get("thread_id", session["session_id"])}


def codex_lineage(payload):
    """Copy only structural identifiers and history boundaries from session_meta."""
    result = {}
    if not isinstance(payload, dict):
        return result
    source = payload.get("source")
    subagent = source.get("subagent") if isinstance(source, dict) else None
    spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
    parent = payload.get("parent_thread_id")
    if parent is None and isinstance(spawn, dict):
        parent = spawn.get("parent_thread_id")
    for key, value in (("root_session_id", payload.get("session_id")),
                       ("parent_thread_id", parent),
                       ("forked_from_id", payload.get("forked_from_id"))):
        if isinstance(value, str) and UUID.fullmatch(value):
            result[key] = value
    for key in ("forked_from_ordinal_exclusive", "subagent_history_start_ordinal"):
        value = payload.get(key)
        if type(value) is int and value >= 0:
            result[key] = value
    base = payload.get("history_base")
    if isinstance(base, dict):
        # The upstream field is called thread_id but points to a physical rollout.
        rollout = base.get("thread_id")
        end = base.get("end_ordinal_exclusive")
        offset = base.get("end_byte_offset")
        if (isinstance(rollout, str) and UUID.fullmatch(rollout)
                and type(end) is int and end >= 0 and type(offset) is int and offset >= 0):
            result["history_base"] = {
                "rollout_id": rollout, "end_ordinal_exclusive": end, "end_byte_offset": offset,
            }
    return result


def discover(homes, *, source="all"):
    sessions, issues = [], []
    for provider, folders in (("codex", ("sessions", "archived_sessions")), ("claude", ("projects",))):
        if source not in ("all", "paseo", provider):
            continue
        for folder in folders:
            # A plain file sorts before its compressed sibling. Prefer it only
            # within that directory, preserving distinct active/archive copies.
            plain = set()
            pattern = "*.jsonl*" if provider == "codex" else "*.jsonl"
            for path in sorted((homes[provider] / folder).rglob(pattern)):
                compressed = provider == "codex" and path.name.endswith(".jsonl.zst")
                if not compressed and not path.name.endswith(".jsonl"):
                    continue
                base = path.with_suffix("") if compressed else path
                if base in plain:
                    continue
                try:
                    info = path.stat()
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    ids = transcript_ids(provider, base.stem)
                    item = {"provider": provider, **ids, "path": str(path),
                            "size_bytes": info.st_size,
                            "archived": folder == "archived_sessions" if provider == "codex" else None,
                            "modified_at": datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(),
                            "status": "available", "paseo": []}
                    if compressed:
                        item["compression"] = "zstd"
                        if zstd_module() is None:
                            item["status"] = "zstd_unavailable"
                    else:
                        plain.add(base)
                    sessions.append(item)
                except OSError as exc:
                    issues.append({"path": str(path), "status": "stat_failed", "error": type(exc).__name__})
    by_id = {}
    for session in sessions:
        for identifier in native_ids(session):
            by_id.setdefault((session["provider"], identifier), []).append(session)
    missing = []
    for path in sorted((homes["paseo"] / "agents").rglob("*.json")):
        try:
            record = checked_json(path.read_bytes())
            persistence = record.get("persistence") or {}
            provider = persistence.get("provider") or record.get("provider")
            candidates = [persistence.get("sessionId"), persistence.get("nativeHandle")]
            candidates = [x for x in candidates if isinstance(x, str)]
            link = {"agent_id": record.get("id", path.stem), "title": record.get("title"),
                    "cwd": record.get("cwd"), "metadata_path": str(path)}
            if not isinstance(link["agent_id"], str) or not isinstance(provider, (str, type(None))):
                raise ValueError("invalid Paseo identity")
            if any(link[key] is not None and not isinstance(link[key], str) for key in ("title", "cwd")):
                raise ValueError("invalid Paseo metadata")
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
        except (OSError, ValueError, AttributeError, TypeError, RecursionError) as exc:
            issues.append({"path": str(path), "status": "invalid_paseo_metadata", "error": type(exc).__name__})
    sources = {key: {"root": str(root), "exists": root.is_dir()} for key, root in homes.items()}
    sources["multica"] = {"status": "not_configured", "reason": "Remote adapter not implemented; deployment access not configured."}
    return {"schema_version": 1, "sources": sources, "sessions": sessions, "missing": missing, "issues": issues}


def nested_metadata(fields, *keys):
    """Never forward whole objects through fields expected to be scalar identifiers."""
    return any(isinstance(fields.get(key), (dict, list)) for key in keys)


def normalize(provider, row, invalid=ignore_invalid):
    if isinstance(row.get("timestamp"), (dict, list)):
        invalid()
        return
    if provider == "codex":
        if row.get("type") != "response_item":
            return
        item = row.get("payload")
        if (not isinstance(item, dict) or not isinstance(item.get("type"), str)
                or nested_metadata(item, "id", "name", "namespace", "call_id")):
            invalid()
            return
        typ = item.get("type")
        if typ == "message" and not isinstance(item.get("role"), str):
            invalid()
            return
        if typ == "message" and item.get("role") in ("user", "assistant"):
            data = text_content(item.get("content"), invalid)
            if data is not None:
                yield ("user_input" if item["role"] == "user" else "assistant_output"), data, item.get("id")
        elif typ in ("function_call", "custom_tool_call"):
            value = item.get("arguments", item.get("input"))
            if typ == "function_call" and isinstance(value, str):
                try:
                    value = checked_json(value)
                except json.JSONDecodeError:
                    pass  # Preserve ordinary tool text.
                except (ValueError, RecursionError):
                    invalid()
                    return
            yield "tool_call", {"name": item.get("name"), "namespace": item.get("namespace"),
                                "call_id": item.get("call_id"), "input": tool_content(value)}, item.get("id")
        elif typ in ("function_call_output", "custom_tool_call_output"):
            yield "tool_result", {"call_id": item.get("call_id"), "name": item.get("name"),
                                  "output": tool_content(item.get("output"))}, item.get("id")
    elif provider == "claude" and row.get("type") in ("user", "assistant"):
        role = row["type"]
        message = row.get("message")
        if not isinstance(message, dict) or nested_metadata(row, "uuid", "sessionId"):
            invalid()
            return
        for block in message_blocks(message.get("content"), invalid):
            typ = block.get("type")
            if typ in ("tool_use", "tool_result") and nested_metadata(
                block, "name", "id", "tool_use_id", "is_error"
            ):
                invalid()
                continue
            if typ == "tool_use":
                yield "tool_call", {"name": block.get("name"), "call_id": block.get("id"),
                                    "input": tool_content(block.get("input"))}, row.get("uuid")
            elif typ == "tool_result":
                yield "tool_result", {"call_id": block.get("tool_use_id"), "output": tool_content(block.get("content")),
                                      "is_error": block.get("is_error", False)}, row.get("uuid")
            elif typ in TEXT_BLOCKS or block_type(block) in MEDIA:
                data = text_content([block])
                if data is not None:
                    yield ("user_input" if role == "user" else "assistant_output"), data, row.get("uuid")


def selected(session, args):
    if args.source == "paseo" and not session.get("paseo"):
        return False
    if args.source not in ("all", "paseo") and session["provider"] != args.source:
        return False
    if getattr(args, "rollout", None):
        return session.get("rollout_id") in args.rollout
    ids = native_ids(session).union(x["agent_id"] for x in session.get("paseo", []))
    return not args.session or bool(ids.intersection(args.session))


def select_inventory(inventory, source, sessions, rollouts=()):
    """Restrict both extracted events and the index saved alongside them."""
    if source == "all" and not sessions and not rollouts:
        return inventory
    inventory = dict(inventory)
    selection = argparse.Namespace(source=source, session=set(sessions or ()), rollout=set(rollouts))
    providers = {"multica"}
    for key in ("sessions", "missing"):
        matches = []
        for item in inventory[key]:
            if not selected(item, selection):
                continue
            links = item["paseo"]
            if sessions and native_ids(item).isdisjoint(selection.session):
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
    inventory = select_inventory(inventory, args.source, args.session, getattr(args, "rollout", ()))
    counts, issues, seen = Counter(), list(inventory["issues"]), set()
    limit_reached = False
    sessions, missing = inventory["sessions"], inventory["missing"]
    for session in sessions:
        path = Path(session["path"])
        lineage = {}
        for line, start, end, row in rows(path, session["size_bytes"], issues):
            if line == 1 and session["provider"] == "codex" and row.get("type") == "session_meta":
                payload = row.get("payload")
                declared = payload.get("id") if isinstance(payload, dict) else None
                thread = session.get("thread_id")
                if (thread and UUID.fullmatch(thread) and isinstance(declared, str)
                        and UUID.fullmatch(declared) and declared.lower() != thread.lower()):
                    issues.append({"path": str(path), "line": line, "status": "thread_id_mismatch"})
                    break
                lineage = codex_lineage(payload)
                if isinstance(payload, dict) and payload.get("history_base") is not None:
                    issues.append({"path": str(path), "line": line,
                                   "status": "history_prefix_not_included"})
            timestamp = row.get("timestamp")

            def invalid(path=path, line=line):
                issue = {"path": str(path), "line": line, "status": "invalid_event_shape"}
                if not issues or issues[-1] != issue:
                    issues.append(issue)

            for index, (kind, data, native_id) in enumerate(normalize(session["provider"], row, invalid)):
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
                if session["provider"] == "codex":
                    event["native_session_id"] = session.get("thread_id", session["session_id"])
                    if session.get("compression") == "zstd":
                        event["provenance"].update(compression="zstd", byte_space="decompressed")
                    if lineage:
                        event["codex_lineage"] = lineage
                    ordinal = row.get("ordinal")
                    if type(ordinal) is int and ordinal >= 0:
                        event["provenance"]["ordinal"] = ordinal
                out.write(json.dumps(event, ensure_ascii=False) + "\n")
                counts[kind] += 1
            if limit_reached:
                break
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
            "Codex .jsonl.zst reads require Python 3.14+ with compression.zstd.\n\n"
            "exit codes:\n"
            "  0  success (or list completed)\n"
            "  1  I/O error, unavailable or damaged Zstandard input, or existing output\n"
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
    if args.rollout and args.source == "claude":
        parser.error("--rollout selects Codex files")
    if args.command == "read" and not (args.session or args.rollout or args.since):
        parser.error("read requires --session, --rollout or --since")
    homes = {key: getattr(args, key + "_home").expanduser().resolve() for key in ("codex", "claude", "paseo")}
    if args.output:
        output = args.output.expanduser().resolve()
        if any(output == root or root in output.parents for root in homes.values()):
            parser.error("output must be outside all source directories")
    inventory = discover(homes, source="codex" if args.rollout else args.source)
    out = sys.stdout
    try:
        if args.output:
            output.parent.mkdir(parents=True, exist_ok=True)
            out = os.fdopen(os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8")
        if args.command == "list":
            inventory = select_inventory(inventory, args.source, args.session, getattr(args, "rollout", ()))
            json.dump(inventory, out, ensure_ascii=False, indent=2)
            out.write("\n")
            summary = {"transcripts": len(inventory["sessions"]), "missing": len(inventory["missing"]),
                       "issues": inventory["issues"], "multica": inventory["sources"]["multica"]}
        else:
            summary = extract(inventory, args, out)
        out.flush()
        print(json.dumps(summary, ensure_ascii=False), file=sys.stderr)
        if args.command == "read" and has_read_error(summary["issues"]):
            return 1
        return 0 if args.command == "list" or summary["events"] else 2
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    finally:
        if out is not sys.stdout:
            out.close()


if __name__ == "__main__":
    raise SystemExit(main())
