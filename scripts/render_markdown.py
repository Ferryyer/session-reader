#!/usr/bin/env python3
"""Render normalized session-reader JSONL as a traceable Markdown transcript."""
import argparse
from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from zoneinfo import ZoneInfo

if __package__:
    from .read_sessions import checked_json
else:
    from read_sessions import checked_json

LOCALE = {
    "zh": {
        "title": "# 会话记录 · Markdown 展开版\n",
        "cleaned_title": "# 会话全文 · 仅去防御性表述\n",
        "count": "共 {count} 条事件。",
        "input": "输入：[标准化事件 JSONL](<{path}>)。{count_text}\n",
        "subtitle": "逐条展开用户输入、助手输出和工具事件，保留原始行链接。\n",
        "masked": "展示处理：邮箱和匹配格式的短期设备码以占位符替换。\n",
        "unknown_time": "时间未知",
        "compressed": "[{provider} 压缩文件](<{path}>) · 解压后第 {line} 行 · 事件 `{event_id}`\n",
        "source": "来源：[{provider} 原始行 {line}](<{path}:{line}>) · 事件 `{event_id}`\n",
        "tool": "工具：`{name}` · 调用标识：`{call_id}`\n",
        "call_id": "调用标识：`{call_id}`\n",
        "missing_call_id": "原记录未提供",
        "attachments": "\n\n附件引用：",
        "email_mask": "[邮箱已省略]",
        "device_mask": "[短期设备码已省略]",
        "labels": {
            "user_input": "用户输入",
            "assistant_output": "助手输出",
            "tool_call": "工具调用",
            "tool_result": "工具返回",
        },
    },
    "en": {
        "title": "# Session Transcript · Expanded Markdown\n",
        "cleaned_title": "# Session Transcript · Non-Defensive Prose\n",
        "count": "{count} events total.",
        "input": "Input: [Normalized events JSONL](<{path}>). {count_text}\n",
        "subtitle": "Full chronological transcript of user inputs, assistant outputs, and tool events with source line links.\n",
        "masked": "Display masking: email addresses and matching short device codes replaced with placeholders.\n",
        "unknown_time": "unknown time",
        "compressed": "[{provider} archive](<{path}>) · decompressed line {line} · event `{event_id}`\n",
        "source": "Source: [{provider} line {line}](<{path}:{line}>) · event `{event_id}`\n",
        "tool": "Tool: `{name}` · call ID: `{call_id}`\n",
        "call_id": "Call ID: `{call_id}`\n",
        "missing_call_id": "not provided",
        "attachments": "\n\nAttachments:",
        "email_mask": "[email omitted]",
        "device_mask": "[short device code omitted]",
        "labels": {
            "user_input": "User Input",
            "assistant_output": "Assistant Output",
            "tool_call": "Tool Call",
            "tool_result": "Tool Result",
        },
    },
}


def resolve_tz(tz_name):
    """Resolve an optional IANA timezone name into a tzinfo object."""
    if not tz_name:
        return None
    try:
        return ZoneInfo(tz_name)
    except (KeyError, ValueError) as exc:
        raise ValueError(f"unknown timezone: {tz_name}") from exc


def format_timestamp(stamp, tz=None, unknown="时间未知"):
    """Format an ISO-8601 timestamp in the target timezone (or local timezone)."""
    if not stamp or not isinstance(stamp, str):
        return unknown
    normalized = re.sub(r"(\.\d{6})\d+", r"\1", stamp.strip())
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            return stamp
        local_dt = dt.astimezone(tz) if tz is not None else dt.astimezone()
        offset = local_dt.strftime("%z")
        if len(offset) == 5:
            offset = f"{offset[:3]}:{offset[3:]}"
        return f"{local_dt:%Y-%m-%d %H:%M:%S} {offset}".strip()
    except (ValueError, OSError, OverflowError):
        return stamp


def expand(value, depth=0):
    """Decode transport wrappers for display; normalized JSONL remains the source."""
    if depth > 8:
        return json.dumps(value, ensure_ascii=False, indent=2)
    if isinstance(value, str):
        try:
            decoded = checked_json(value)
        except (ValueError, RecursionError):
            return value
        if isinstance(decoded, (dict, list)):
            return expand(decoded, depth + 1)
        return value
    if isinstance(value, list):
        return "\n\n".join(expand(v, depth + 1) for v in value)
    if isinstance(value, dict) and value.get("type") in ("input_text", "text", "output_text"):
        return expand(value.get("text", ""), depth + 1)
    if isinstance(value, dict) and "output" in value and ("exit_code" in value or "wall_time_seconds" in value):
        metadata = {k: v for k, v in value.items() if k != "output"}
        return json.dumps(metadata, ensure_ascii=False) + "\n\n" + expand(value["output"], depth + 1)
    return json.dumps(value, ensure_ascii=False, indent=2)


def redact(text, lang="zh"):
    """Display-only masking of email addresses and short device-code patterns."""
    strings = LOCALE.get(lang, LOCALE["zh"])
    text = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", strings["email_mask"], text)
    return re.sub(r"\b[A-Z0-9]{4}-[A-Z0-9]{5}\b", strings["device_mask"], text)


def fenced(text):
    """Wrap text in a Markdown code fence longer than any backtick run inside."""
    longest = max((len(x) for x in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text}\n{fence}\n"


def iter_render(events, input_path, mask_contact=False, event_count=None, tz_name=None, lang="zh"):
    """Yield Markdown sections for an iterable of normalized event dicts."""
    strings = LOCALE.get(lang, LOCALE["zh"])
    tz = resolve_tz(tz_name)
    yield strings["title"]
    count_text = strings["count"].format(count=event_count) if event_count is not None else ""
    yield strings["input"].format(path=input_path.resolve(), count_text=count_text)
    yield strings["subtitle"]
    if mask_contact:
        yield strings["masked"]
    for number, event in enumerate(events, 1):
        source = event["provenance"]
        stamp = format_timestamp(event.get("timestamp"), tz=tz, unknown=strings["unknown_time"])
        kind, data = event["kind"], event["data"]
        label = strings["labels"].get(kind, kind)
        yield f"## {number:03d} · {label} · {stamp}\n"
        reference = "compressed" if source.get("byte_space") == "decompressed" else "source"
        yield strings[reference].format(
            provider=event["provider"],
            line=source["line"],
            path=source["path"],
            event_id=event["event_id"][:12],
        )
        if kind == "tool_call":
            call_id = data.get("call_id") or strings["missing_call_id"]
            yield strings["tool"].format(name=data.get("name"), call_id=call_id)
            body = expand(data.get("input"))
        elif kind == "tool_result":
            call_id = data.get("call_id") or strings["missing_call_id"]
            yield strings["call_id"].format(call_id=call_id)
            body = expand(data.get("output"))
        else:
            body = data.get("text", "")
            if data.get("attachments"):
                body += strings["attachments"] + expand(data["attachments"])
        yield fenced(redact(body, lang=lang) if mask_contact else body)


def render(events, input_path, mask_contact=False, tz_name=None, lang="zh"):
    """Render an in-memory sequence of events to a single Markdown string."""
    return "\n".join(iter_render(events, input_path, mask_contact, len(events), tz_name=tz_name, lang=lang))


@contextmanager
def markdown_output(path):
    """Stage a private file and publish it only if the destination is still free."""
    path = path.expanduser()
    resolved = path.resolve()
    for key, default in (("CODEX_HOME", "~/.codex"), ("CLAUDE_CONFIG_DIR", "~/.claude"),
                         ("PASEO_HOME", "~/.paseo")):
        home = Path(os.environ.get(key, default)).expanduser().resolve()
        if resolved == home or home in resolved.parents:
            raise ValueError("output must be outside source directories")
    if os.path.lexists(path):
        raise FileExistsError(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    staged = tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=".session-", suffix=".partial",
        mode="w", encoding="utf-8", delete=False,
    )
    try:
        with staged:
            yield staged
        # POSIX rename can replace a concurrent writer. A hard link never does.
        if os.name == "nt":
            os.rename(staged.name, path)
        else:
            os.link(staged.name, path)
    finally:
        Path(staged.name).unlink(missing_ok=True)


def main():
    """CLI entry point for rendering normalized JSONL events to Markdown."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  session-render ./events.jsonl ./01-expanded.md\n"
            "  session-render ./events.jsonl ./01-expanded.md --lang en --tz UTC --mask-contact"
        ),
    )
    parser.add_argument("input", type=Path, help="path to normalized events.jsonl")
    parser.add_argument("output", type=Path, help="new output Markdown path (created with mode 0600)")
    parser.add_argument(
        "--mask-contact",
        action="store_true",
        help="mask email addresses and short device-code patterns in this display copy",
    )
    parser.add_argument(
        "--tz",
        default=None,
        help="IANA timezone for display timestamps (e.g. Asia/Shanghai, UTC; default: local system timezone)",
    )
    parser.add_argument(
        "--lang",
        choices=("zh", "en"),
        default="zh",
        help="heading and label language (default: zh)",
    )
    args = parser.parse_args()
    try:
        resolve_tz(args.tz)
        with args.input.open(encoding="utf-8") as stream:
            count = sum(1 for line in stream if line.strip())
        characters = 0
        with args.input.open(encoding="utf-8") as source, markdown_output(args.output) as stream:
            events = (json.loads(line) for line in source if line.strip())
            for chunk in iter_render(events, args.input, args.mask_contact, count, tz_name=args.tz, lang=args.lang):
                stream.write(chunk + "\n")
                characters += len(chunk) + 1
        print(json.dumps({"events": count, "characters": characters, "output": str(args.output)}, ensure_ascii=False))
        return 0
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
