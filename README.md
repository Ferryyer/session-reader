# session-reader

[![skills.sh](https://skills.sh/b/Ferryyer/session-reader?style=flat-square)](https://skills.sh/Ferryyer/session-reader)

Read-only local agent transcript discovery, normalization, and traceable Markdown rendering for **Codex**, **Claude Code** (including subagents), and **Paseo** — built on Python 3.9+ with **zero third-party runtime dependencies**.

> **中文简介**：零第三方依赖的 Python 3.9+ 本地智能体会话只读提取工具与 Agent Skill，支持完整扫描 **Codex**（含未归档与写入中会话）、**Claude Code**（含子代理）及 **Paseo** 本地日志，输出带精确字节/行号溯源的 `events.jsonl`、`01-expanded.md` 以及仅剔除空洞防御性措辞的 `02-no-defensive.md` 全文。

Works both as a standalone CLI toolkit (`session-reader`, `session-export`, `session-render`, `session-clean`) and directly as an open Agent Skill (`SKILL.md` + `scripts/`).

---

## Features

- **Zero third-party dependencies**: Pure Python 3.9+ standard library (`json`, `sqlite3`, `pathlib`, `zoneinfo`, `hashlib`, `argparse`).
- **Complete source discovery**:
  - **Codex**: Scans both `sessions/` (active/unarchived) and `archived_sessions/`, extracting `response_item` user inputs, assistant outputs, and tool calls/results while skipping mirrored `event_msg` rows, system/developer prompts, and reasoning blocks. Optionally reads session titles read-only from `state_*.sqlite`.
  - **Claude Code**: Scans `projects/**/*.jsonl`, including **subagent** transcripts (`subagents/*.jsonl`), keeping subagent `transcript_id` distinct while preserving `native_session_id`, and correctly treating `tool_result` blocks inside `user` records as `tool_result` (not `user_input`).
  - **Paseo**: Scans `agents/*.json` and links `provider` / `sessionId` / `nativeHandle` to native Codex or Claude transcripts, deduplicates aliases pointing to the same native transcript, and explicitly reports `missing_transcript` when native logs are absent.
- **Faithful, non-summarized export**: Preserves full chronological inputs, outputs, tool call arguments, and tool outputs with deterministic `event_id` hashes and source provenance (`path`, `line`, `byte_start`, `byte_end`, `snapshot_size_bytes`).
- **Safe surgical prose cleanup**: `remove_defensive.py` / `session-clean` applies reviewed, exact-match local wording edits (`defensive-edits.jsonl`) to assistant prose only, rejecting any edit that is ambiguous or overlaps user inputs, tool payloads, fenced code blocks, inline code, links, blockquotes, or tables.

---

## Privacy & Safety Guarantees

- **Strictly read-only on source data**: Never modifies source transcripts, SQLite databases (opened with `?mode=ro`), or application directories. Historical commands and tool calls are treated purely as data and never executed.
- **Output isolation & strict permissions**: Refuses to write inside any source directory (`CODEX_HOME`, `CLAUDE_CONFIG_DIR`, `PASEO_HOME`). Refuses to overwrite existing files or export directories (`O_EXCL` / `mkdir(..., exist_ok=False)`). Creates output directories with `0700` and files with `0600` permissions.
- **Snapshot-bounded reads**: Reads only up to each file's discovered `size_bytes` boundary; incomplete trailing lines from active sessions are safely deferred and reported as `incomplete_tail` without crashing or reading partial JSON.
- **Private & binary filtering**: Excludes `thinking`, `redacted_thinking`, and `reasoning` blocks. Omits binary image/audio payloads (`binary_omitted: true`) while preserving non-`data:` references (`path`, `file_id`, `mime_type`, `url`).
- **Optional display masking**: Pass `--mask-contact` to `session-render` or `session-export` to mask email addresses and short device-code patterns (`XXXX-XXXXX`) in the rendered Markdown copy.

---

## Quick Start

### 1. Install as a CLI package

```bash
git clone https://github.com/Ferryyer/session-reader.git
cd session-reader
pip install -e .
```

This registers four CLI commands:

| Command | Script equivalent | Purpose |
| --- | --- | --- |
| `session-export` | `python3 scripts/export_all.py` | Discover and export all local sessions into a new directory |
| `session-reader` | `python3 scripts/read_sessions.py` | List sessions or extract filtered events (`--session`, `--since`, `--until`) |
| `session-render` | `python3 scripts/render_markdown.py` | Render normalized `events.jsonl` to traceable Markdown (`01-expanded.md`) |
| `session-clean` | `python3 scripts/remove_defensive.py` | Apply verified local edits to assistant prose (`02-no-defensive.md`) |

### 2. Install as an Agent Skill (Claude Code / Codex / Cursor / Antigravity)

Install across 75+ coding agents with one command:

```bash
npx skills add Ferryyer/session-reader
```

Or copy manually without `pip install` (the scripts run directly with `python3`):

```bash
cp -R session-reader ~/.codex/skills/session-reader
```

Or invoke directly from the repository root with `python3 scripts/export_all.py ...`.

---

## CLI Usage

### Export all sessions (including unarchived & active)

```bash
session-export ~/Documents/session-reader/2026-11-30
# Or without installing:
python3 scripts/export_all.py ~/Documents/session-reader/2026-11-30
```

Options:
- `--lang {zh,en}`: Heading and label language in `01-expanded.md` (default: `zh`)
- `--tz TZ`: IANA timezone for display timestamps, e.g. `UTC` or `Asia/Shanghai` (default: local system timezone)
- `--mask-contact`: Mask emails and short device-code patterns in Markdown output
- `--codex-home`, `--claude-home`, `--paseo-home`: Override default `~/.codex`, `~/.claude`, `~/.paseo` directories (also respects `CODEX_HOME`, `CLAUDE_CONFIG_DIR`, `PASEO_HOME`)

Outputs inside the new directory:
- `inventory.json` — discovered transcripts, missing Paseo links, and discovery issues
- `manifest.json` — per-session metadata, event counts, and archive status
- `run-summary.json` — totals, `codex_unarchived` / `codex_archived`, `growing_since_snapshot`, and issues
- `sessions/<provider>-<session_id>/events.jsonl` & `01-expanded.md`

### List or query specific sessions / time windows

```bash
# List discovered transcripts
session-reader list --output ./inventory.json

# Extract a specific session (repeatable --session)
session-reader read --session SESSION_ID --output ./events.jsonl

# Extract events in a timezone-aware [since, until) window
session-reader read \
  --since 2026-11-09T00:00:00+08:00 \
  --until 2026-11-16T00:00:00+08:00 \
  --source all \
  --output ./events.jsonl
```

### Render Markdown & apply defensive-phrasing edits

```bash
# Render normalized JSONL to Markdown
session-render ./events.jsonl ./01-expanded.md --lang en --tz UTC

# Apply exact-match prose edits from defensive-edits.jsonl
# Each line: {"event_id":"...","before":"exact unique substring","after":"replacement"}
session-clean ./events.jsonl ./defensive-edits.jsonl ./02-no-defensive.md
```

---

## Normalized Event Schema

Each line in `events.jsonl` is a JSON object (`schema_version: 1`):

- `event_id`: Deterministic SHA-256 hex digest of provider, session, record ID/line, block index, kind, timestamp, and data
- `provider`: `"codex"` or `"claude"`
- `session_id`: Normalized session/transcript ID (UUID for Codex, file stem for Claude/subagents)
- `native_session_id`: Native `sessionId` when present (links Claude subagents back to parent session)
- `timestamp`: Original event timestamp
- `kind`: `"user_input"` | `"assistant_output"` | `"tool_call"` | `"tool_result"`
- `data`: Normalized payload (`text`/`attachments`, `name`/`call_id`/`input`, or `call_id`/`output`)
- `paseo`: Associated Paseo agent metadata (`agent_id`, `title`, `cwd`, `metadata_path`)
- `provenance`: Exact source file `path`, `line`, `byte_start`, `byte_end`, `snapshot_size_bytes`, `record_id`, `block_index`, and `archived`

---

## Development & Tests

```bash
python3 -m unittest discover -s scripts -p 'test_*.py' -v
```

All tests use isolated temporary directories and never read or write real `~/.codex`, `~/.claude`, or `~/.paseo` data.

## License

[MIT](LICENSE) © 2026 Ferryyer
