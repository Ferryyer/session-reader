#!/usr/bin/env python3
"""Apply reviewed, event-specific wording edits and render the complete transcript."""
import argparse
from collections import defaultdict
import json
import os
from pathlib import Path
import re
import sys

try:
    from . import render_markdown as markdown
except ImportError:
    import render_markdown as markdown


def protected_spans(text):
    """Return character spans for fenced code, inline code, links, and quoted lines."""
    spans = []
    offset = 0
    fence = None
    start = 0
    for line in text.splitlines(keepends=True):
        match = re.match(r"^\s*(`{3,}|~{3,})", line)
        if fence:
            if match and match.group(1)[0] == fence[0] and len(match.group(1)) >= len(fence):
                spans.append((start, offset + len(line)))
                fence = None
        elif match:
            fence = match.group(1)
            start = offset
        elif line.lstrip().startswith((">", "|")):
            spans.append((offset, offset + len(line)))
        offset += len(line)
    if fence:
        spans.append((start, len(text)))
    spans.extend((m.start(), m.end()) for m in re.finditer(r"!?\[[^\]\n]*\]\([^\n]*?\)", text))
    spans.extend((m.start(), m.end()) for m in re.finditer(r"(`+)[^`\n]*?\1", text))
    return spans


def _validate_edit(edit, require_event_id=False):
    if not isinstance(edit, dict):
        raise ValueError("each edit must be a JSON object")
    keys = ("event_id", "before", "after") if require_event_id else ("before", "after")
    for key in keys:
        if not isinstance(edit.get(key), str):
            raise ValueError(f"edit field {key!r} must be a string")


def apply_edits(event, edits):
    """Apply unique, non-overlapping edits to assistant prose only."""
    if not edits:
        return event
    if event["kind"] != "assistant_output":
        raise ValueError("only assistant prose may be edited")
    body = event["data"].get("text", "")
    protected = protected_spans(body)
    changes = []
    for edit in edits:
        _validate_edit(edit, require_event_id=False)
        before, after = edit["before"], edit["after"]
        if not before or body.count(before) != 1:
            raise ValueError("edit must match exactly once")
        start = body.index(before)
        end = start + len(before)
        if any(start < b and end > a for a, b in protected):
            raise ValueError("edit overlaps code or quotation")
        if any(start < b and end > a for a, b, _ in changes):
            raise ValueError("overlapping edits")
        changes.append((start, end, after))
    for start, end, after in sorted(changes, reverse=True):
        body = body[:start] + after + body[end:]
    return {**event, "data": {**event["data"], "text": body}}


def render_cleaned(input_path, output_path, edits, tz_name=None, lang="zh"):
    """Validate and apply edits across events.jsonl and write cleaned Markdown atomically."""
    markdown.resolve_tz(tz_name)
    grouped = defaultdict(list)
    for edit in edits:
        _validate_edit(edit, require_event_id=True)
        grouped[edit["event_id"]].append(edit)
    with input_path.open(encoding="utf-8") as stream:
        count = sum(1 for row in stream if row.strip())
    seen = set()

    def events():
        with input_path.open(encoding="utf-8") as stream:
            for row in stream:
                if not row.strip():
                    continue
                event = json.loads(row)
                eid = event["event_id"]
                if eid in grouped:
                    seen.add(eid)
                yield apply_edits(event, grouped.get(eid, []))
        if set(grouped) - seen:
            raise ValueError("edit references missing event")

    # Write a sibling temporary file so a rejected edit leaves no partial deliverable.
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp = output_path.with_name(output_path.name + ".partial")
    if output_path.exists():
        raise FileExistsError(output_path)
    strings = markdown.LOCALE.get(lang, markdown.LOCALE["zh"])
    try:
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as out:
            for index, chunk in enumerate(
                markdown.iter_render(events(), input_path, event_count=count, tz_name=tz_name, lang=lang)
            ):
                if index == 0:
                    chunk = strings["cleaned_title"]
                out.write(chunk + "\n")
        temp.rename(output_path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return dict(events=count, edited_events=len(seen), edits=len(edits))


def main():
    """CLI entry point for applying defensive-phrasing edit lists to transcripts."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  session-clean ./events.jsonl ./defensive-edits.jsonl ./02-no-defensive.md\n"
            "  session-clean ./events.jsonl ./defensive-edits.jsonl ./02-no-defensive.md --lang en --tz UTC"
        ),
    )
    parser.add_argument("input", type=Path, help="path to normalized events.jsonl")
    parser.add_argument("edits", type=Path, help="path to defensive-edits.jsonl")
    parser.add_argument("output", type=Path, help="new output Markdown path (created with mode 0600)")
    parser.add_argument(
        "--tz",
        default=None,
        help="IANA timezone for display timestamps (default: local system timezone)",
    )
    parser.add_argument(
        "--lang",
        choices=("zh", "en"),
        default="zh",
        help="heading and label language (default: zh)",
    )
    args = parser.parse_args()
    try:
        edits = [json.loads(row) for row in args.edits.read_text(encoding="utf-8").splitlines() if row.strip()]
        summary = render_cleaned(args.input, args.output, edits, tz_name=args.tz, lang=args.lang)
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
